#!/usr/bin/env python3
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any


def load_loop_module():
    module_path = Path(__file__).resolve().with_name("run_power_cycle_tinycap_loop.py")
    spec = importlib.util.spec_from_file_location("power_cycle_tinycap_loop", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load module: {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


loop = load_loop_module()
flow = loop.flow
once = loop.once


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_stop_at(value: str | None) -> datetime | None:
    if not value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            pass
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            parsed = datetime.strptime(value, fmt)
            now = datetime.now()
            return now.replace(hour=parsed.hour, minute=parsed.minute, second=parsed.second, microsecond=0)
        except ValueError:
            pass
    raise ValueError("--stop-at must be HH:MM, HH:MM:SS, YYYY-MM-DD HH:MM, or YYYY-MM-DD HH:MM:SS")


def append_err_record(path: Path, iteration: int, remote_pcm: str, errors: list[str]) -> None:
    if not errors:
        return
    with path.open("a", encoding="utf-8", errors="replace") as file_obj:
        file_obj.write(f"iteration={iteration}\t{remote_pcm}\t" + "; ".join(errors) + "\n")


def append_record_tag(log_path: Path, lock: threading.Lock, index: int, total: int, remote_pcm: str) -> None:
    filename = remote_pcm.rstrip("/").rsplit("/", 1)[-1]
    once.append_log(
        log_path,
        lock,
        (
            f"\n[{once.now_text()}][RECORD_TAG] ===== iteration {index}/{total} "
            f"record={filename} remote={remote_pcm} =====\n"
        ),
    )


def host_marker(host: Any, command: str, marker: str, timeout: float) -> tuple[bool, str, bool]:
    return flow.host_command_with_marker(host, command, marker, timeout=timeout)


def make_bucket_dir(args: argparse.Namespace, bucket_index: int) -> str:
    if bucket_index not in args.bucket_dirs:
        base = args.task_remote_dir_name or datetime.now().strftime("%Y%m%d%H%M%S")
        name = base if bucket_index == 0 else datetime.now().strftime("%Y%m%d%H%M%S")
        while name in args.bucket_dirs.values():
            time.sleep(1.0)
            name = datetime.now().strftime("%Y%m%d%H%M%S")
        args.bucket_dirs[bucket_index] = f"{args.remote_record_root.rstrip('/')}/{name}"
    return args.bucket_dirs[bucket_index]


def check_pcm(host: Any, remote_pcm: str, expected_bytes: int, tolerance: float, expected_file_bytes: int) -> dict[str, Any]:
    check = loop.check_remote_pcm_root_shell(host, remote_pcm, expected_bytes, tolerance)
    size = check.get("size_bytes")
    if size is not None:
        delta = int(size) - expected_file_bytes
        check["expected_file_bytes"] = expected_file_bytes
        check["expected_file_delta"] = delta
        check["expected_file_size_ok"] = delta == 0
    return check


def sync_and_recheck_pcm(
    host: Any,
    remote_pcm: str,
    expected_bytes: int,
    tolerance: float,
    expected_file_bytes: int,
    sync_timeout: float,
    post_sync_wait: float,
) -> dict[str, Any]:
    marker = "SYNC_DONE_" + datetime.now().strftime("%H%M%S")
    _, text, marker_ok = host_marker(host, f"sync; echo {marker}", marker, timeout=sync_timeout)
    if post_sync_wait > 0:
        time.sleep(post_sync_wait)
    check = check_pcm(host, remote_pcm, expected_bytes, tolerance, expected_file_bytes)
    return {
        "marker_ok": marker_ok,
        "detail_tail": text[-1200:],
        "remote_check": check,
    }


def retry_tinyplay(
    host: Any,
    tool_log: Path,
    lock: threading.Lock,
    play_command: str,
    retry_count: int,
    retry_interval: float,
) -> dict[str, Any]:
    attempts: list[dict[str, Any]] = []
    combined = ""
    for attempt in range(1, retry_count + 1):
        since = time.monotonic()
        ok = host.write_line(play_command)
        found = host.wait_for_text("Playing sample:", timeout=retry_interval, since=since)
        text = host.text_since(since)
        combined += text
        attempt_result = {
            "attempt": attempt,
            "write_ok": ok,
            "playing_seen": found.ok,
            "detail_tail": text[-800:],
        }
        attempts.append(attempt_result)
        once.append_log(
            tool_log,
            lock,
            f"[{once.now_text()}] tinyplay attempt {attempt}/{retry_count} playing_seen={found.ok}\n",
        )
        if found.ok:
            return {
                "ok": True,
                "attempts": attempts,
                "playing_seen": True,
                "detail_tail": combined[-2000:],
            }
    return {
        "ok": False,
        "attempts": attempts,
        "playing_seen": False,
        "detail_tail": combined[-2000:],
    }


def remove_remote_file(host: Any, remote_pcm: str) -> None:
    remote_dir, filename = remote_pcm.rstrip("/").rsplit("/", 1)
    flow.host_command(host, f"cd {remote_dir}", timeout=0.5)
    flow.host_command(host, f"rm -f {filename}", timeout=0.5)


def capture_once(
    host: Any,
    tool_log: Path,
    lock: threading.Lock,
    remote_dir: str,
    remote_pcm: str,
    args: argparse.Namespace,
) -> dict[str, Any]:
    filename = remote_pcm.rstrip("/").rsplit("/", 1)[-1]
    dir_marker = "USB_RECORD_DIR_" + datetime.now().strftime("%H%M%S")
    mkdir_command = f"mkdir -p {remote_dir}; cd {remote_dir}; pwd; echo {dir_marker}"
    mkdir_ok, mkdir_text, mkdir_marker_ok = host_marker(host, mkdir_command, dir_marker, timeout=8.0)
    play = retry_tinyplay(
        host=host,
        tool_log=tool_log,
        lock=lock,
        play_command=f"tinyplay {args.host_audio_path} &",
        retry_count=args.play_retry_count,
        retry_interval=args.play_retry_interval,
    )
    if not play["ok"]:
        return {
            "mkdir_command": mkdir_command,
            "mkdir_write_ok": mkdir_ok,
            "mkdir_marker_ok": mkdir_marker_ok,
            "playback": play,
            "playing_seen": False,
            "capturing_seen": False,
            "captured_frames_seen": False,
            "detail_tail": (mkdir_text + play.get("detail_tail", ""))[-2000:],
        }

    tinycap_command = f"tinycap {filename} {args.tinycap_extra}"
    cap_since = time.monotonic()
    cap_ok = host.write_line(tinycap_command)
    cap_started = host.wait_for_text("Capturing sample:", timeout=args.capture_start_timeout, since=cap_since)
    elapsed = time.monotonic() - cap_since
    sleep_seconds = max(0.0, args.check_delay - elapsed)
    once.append_log(
        tool_log,
        lock,
        (
            f"[{once.now_text()}] tinycap started={cap_started.ok}; "
            f"wait {sleep_seconds:.1f}s more ({args.check_delay:.1f}s after command) before check\n"
        ),
    )
    time.sleep(sleep_seconds)
    cap_text = host.text_since(cap_since)
    combined = mkdir_text + play.get("detail_tail", "") + cap_text
    return {
        "mkdir_command": mkdir_command,
        "mkdir_write_ok": mkdir_ok,
        "mkdir_marker_ok": mkdir_marker_ok,
        "playback": play,
        "playing_seen": play["playing_seen"],
        "tinycap_command": tinycap_command,
        "tinycap_write_ok": cap_ok,
        "capturing_seen": "Capturing sample:" in combined,
        "captured_frames_seen": "Captured" in cap_text,
        "detail_tail": combined[-2500:],
    }


def run_iteration(
    index: int,
    args: argparse.Namespace,
    csk: Any,
    host: Any,
    tool_log: Path,
    csk_log: Path,
    power_log: Path,
    lock: threading.Lock,
) -> dict[str, Any]:
    tag = datetime.now().strftime("%Y%m%d%H%M%S")
    bucket_index = (index - 1) // args.records_per_dir
    remote_dir = make_bucket_dir(args, bucket_index)
    remote_pcm = f"{remote_dir.rstrip('/')}/{tag}.pcm"
    expected_bytes = int(args.sample_rate * args.channels * (args.bits // 8) * args.record_seconds)
    result: dict[str, Any] = {
        "iteration": index,
        "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "tag": tag,
        "remote_dir": remote_dir,
        "remote_pcm": remote_pcm,
        "expected_bytes": expected_bytes,
        "expected_file_bytes": args.expected_file_bytes,
        "attempts": [],
    }
    append_record_tag(csk_log, lock, index, args.iterations, remote_pcm)
    once.append_log(
        tool_log,
        lock,
        f"\n[{once.now_text()}] ===== iteration {index}/{args.iterations} remote_pcm={remote_pcm} =====\n",
    )

    final_errors: list[str] = []
    for flow_attempt in range(1, args.max_same_record_restarts + 2):
        attempt: dict[str, Any] = {"flow_attempt": flow_attempt, "errors": []}
        result["attempts"].append(attempt)
        try:
            if flow_attempt > 1:
                remove_remote_file(host, remote_pcm)
                once.append_log(
                    tool_log,
                    lock,
                    f"[{once.now_text()}] retry same record after reboot; remote_pcm={remote_pcm}\n",
                )
            power_result = once.power_cycle_with_retries(
                csk=csk,
                host=host,
                power_port=args.power_port,
                power_baud=args.power_baud,
                serial_log=power_log,
                tool_log=tool_log,
                lock=lock,
                max_retries=args.max_power_retries,
                off_wait=args.off_wait,
                command_read_seconds=args.power_read_seconds,
                boot_timeout=args.boot_timeout,
                tag=f"{tag}_{flow_attempt}",
            )
            attempt["power_cycle"] = power_result
            if not power_result["ok"]:
                attempt["errors"].append("power cycle failed")
                final_errors = attempt["errors"]
                continue
            time.sleep(args.stable_wait)

            serial_marker = f"SERIAL_READY_{tag}_{flow_attempt}"
            _, serial_text, serial_ok = host_marker(host, f"echo {serial_marker}", serial_marker, timeout=4.0)
            attempt["host_serial_ready"] = {"ok": serial_ok, "detail_tail": serial_text[-800:]}
            if not serial_ok:
                attempt["errors"].append("host serial echo failed after boot")
                final_errors = attempt["errors"]
                continue

            root_shell = loop.enter_root_shell(host, f"{tag}_{flow_attempt}")
            attempt["root_shell"] = root_shell
            if not root_shell["ok"]:
                attempt["errors"].append("failed to enter root shell")
                final_errors = attempt["errors"]
                continue

            middleware_marker = f"MIDDLEWARE_STOPPED_{tag}_{flow_attempt}"
            _, middleware_text, middleware_ok = host_marker(
                host,
                f"stop iflytek_audio_middleware; echo {middleware_marker}",
                middleware_marker,
                timeout=8.0,
            )
            attempt["stop_iflytek_audio_middleware"] = {
                "marker_ok": middleware_ok,
                "detail_tail": middleware_text[-1000:],
            }
            if not middleware_ok:
                attempt["errors"].append("stop iflytek_audio_middleware marker not returned")
                final_errors = attempt["errors"]
                continue
            time.sleep(args.after_stop_wait)

            file_ready = flow.wait_for_remote_path(
                host=host,
                file_path=args.host_audio_path,
                tag=f"{tag}_{flow_attempt}",
                timeout=args.host_file_timeout,
                tool_log=tool_log,
                lock=lock,
                use_root=False,
            )
            attempt["host_audio_file"] = file_ready
            if not file_ready["ok"]:
                attempt["errors"].append(f"host audio file not ready: {args.host_audio_path}")
                final_errors = attempt["errors"]
                continue

            sequence = capture_once(host, tool_log, lock, remote_dir, remote_pcm, args)
            attempt["sequence"] = sequence
            if not sequence.get("playing_seen"):
                attempt["errors"].append(f"tinyplay failed after {args.play_retry_count} retries; reboot and keep same record name")
                final_errors = attempt["errors"]
                continue
            if not sequence.get("capturing_seen"):
                attempt["errors"].append("tinycap did not report Capturing sample")
                final_errors = attempt["errors"]
                continue

            remote_check = check_pcm(host, remote_pcm, expected_bytes, args.size_tolerance, args.expected_file_bytes)
            attempt["remote_check"] = remote_check
            if not remote_check.get("marker_ok"):
                attempt["errors"].append("remote file check marker not returned")
            size = remote_check.get("size_bytes")
            if size is None:
                attempt["errors"].append(f"could not parse remote file size for {remote_pcm}")
            elif not remote_check.get("expected_file_size_ok"):
                attempt["errors"].append(
                    f"remote file size {size} differs from fixed expected {args.expected_file_bytes} "
                    f"by {remote_check.get('expected_file_delta')} bytes"
                )
            if not attempt["errors"]:
                sync_check = sync_and_recheck_pcm(
                    host=host,
                    remote_pcm=remote_pcm,
                    expected_bytes=expected_bytes,
                    tolerance=args.size_tolerance,
                    expected_file_bytes=args.expected_file_bytes,
                    sync_timeout=args.sync_timeout,
                    post_sync_wait=args.post_sync_wait,
                )
                attempt["sync_and_recheck"] = sync_check
                remote_check = sync_check["remote_check"]
                attempt["remote_check"] = remote_check
                if not sync_check.get("marker_ok"):
                    attempt["errors"].append("sync marker not returned before next power cycle")
                size = remote_check.get("size_bytes")
                if size is None:
                    attempt["errors"].append(f"could not parse post-sync remote file size for {remote_pcm}")
                elif not remote_check.get("expected_file_size_ok"):
                    attempt["errors"].append(
                        f"post-sync remote file size {size} differs from fixed expected {args.expected_file_bytes} "
                        f"by {remote_check.get('expected_file_delta')} bytes"
                    )
            if attempt["errors"]:
                final_errors = attempt["errors"]
                continue

            result["remote_check"] = remote_check
            result["sequence"] = sequence
            result["ok"] = True
            result["errors"] = []
            result["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            return result
        except Exception as exc:
            attempt["errors"].append(str(exc))
            final_errors = attempt["errors"]
            once.append_log(tool_log, lock, f"[{once.now_text()}] iteration {index} attempt {flow_attempt} ERROR {exc}\n")

    result["ok"] = False
    result["errors"] = list(dict.fromkeys(final_errors))
    result["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    last_attempt = result["attempts"][-1] if result["attempts"] else {}
    if "remote_check" in last_attempt:
        result["remote_check"] = last_attempt["remote_check"]
    if "sequence" in last_attempt:
        result["sequence"] = last_attempt["sequence"]
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="USB-record stress loop with playback retry and same-record reboot retry.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--task-name", default=None)
    parser.add_argument("--iterations", type=int, default=5)
    parser.add_argument("--csk-port", default="COM4")
    parser.add_argument("--csk-baud", type=int, default=921600)
    parser.add_argument("--host-port", default="COM7")
    parser.add_argument("--host-baud", type=int, default=115200)
    parser.add_argument("--power-port", default="COM5")
    parser.add_argument("--power-baud", type=int, default=115200)
    parser.add_argument("--max-power-retries", type=int, default=3)
    parser.add_argument("--max-same-record-restarts", type=int, default=3)
    parser.add_argument("--off-wait", type=float, default=2.0)
    parser.add_argument("--power-read-seconds", type=float, default=2.0)
    parser.add_argument("--boot-timeout", type=float, default=90.0)
    parser.add_argument("--stable-wait", type=float, default=10.0)
    parser.add_argument("--remote-record-root", default="/data/record")
    parser.add_argument("--records-per-dir", type=int, default=100)
    parser.add_argument("--task-remote-dir-name", default=None)
    parser.add_argument("--host-audio-path", default="/data/sao40s.wav")
    parser.add_argument("--host-file-timeout", type=float, default=120.0)
    parser.add_argument("--tinycap-extra", default="-d 0 -c 8 -r 16000 -b 16 -p 512 -T 50")
    parser.add_argument("--record-seconds", type=float, default=50.0)
    parser.add_argument("--check-delay", type=float, default=55.0)
    parser.add_argument("--capture-start-timeout", type=float, default=15.0)
    parser.add_argument("--play-retry-count", type=int, default=10)
    parser.add_argument("--play-retry-interval", type=float, default=3.0)
    parser.add_argument("--sample-rate", type=int, default=16000)
    parser.add_argument("--channels", type=int, default=8)
    parser.add_argument("--bits", type=int, default=16)
    parser.add_argument("--expected-file-bytes", type=int, default=12812332)
    parser.add_argument("--size-tolerance", type=float, default=0.08)
    parser.add_argument("--sync-timeout", type=float, default=180.0)
    parser.add_argument("--post-sync-wait", type=float, default=1.0)
    parser.add_argument("--after-stop-wait", type=float, default=3.0)
    parser.add_argument("--stop-at", default=None, help="Stop starting new iterations at local time, e.g. 17:00.")
    parser.add_argument(
        "--min-start-seconds",
        type=float,
        default=0.0,
        help="With --stop-at, do not start a new iteration unless at least this many seconds remain.",
    )
    args = parser.parse_args()
    try:
        stop_at = parse_stop_at(args.stop_at)
    except ValueError as exc:
        parser.error(str(exc))
    args.bucket_dirs = {}

    root = Path(args.root).resolve()
    task_name = args.task_name or f"task_{datetime.now().strftime('%Y%m%d_%H%M%S')}_usb_record_stress"
    if args.task_remote_dir_name is None:
        args.task_remote_dir_name = datetime.now().strftime("%Y%m%d%H%M%S")
    task_dir = root / "record" / task_name
    task_dir.mkdir(parents=True, exist_ok=True)
    tool_log = task_dir / "tool.log"
    csk_log = task_dir / f"{once.safe_log_component(args.csk_port)}_CSK算法日志.log"
    host_log = task_dir / f"{once.safe_log_component(args.host_port)}_上位机播音串口.log"
    power_log = task_dir / f"{once.safe_log_component(args.power_port)}_上下电控制串口.log"
    summary_path = task_dir / "summary.json"
    err_path = task_dir / "errRecord.txt"
    log_lock = threading.Lock()

    for path, header in (
        (tool_log, "bootship USB record stress task"),
        (csk_log, f"CSK algorithm log\nport={args.csk_port}@{args.csk_baud}"),
        (host_log, f"Host serial log\nport={args.host_port}@{args.host_baud}"),
        (power_log, f"Power control serial log\nport={args.power_port}@{args.power_baud}"),
    ):
        path.write_text(f"{header}\nstarted={once.now_text()}\n", encoding="utf-8")
    if err_path.exists():
        err_path.unlink()

    summary: dict[str, Any] = {
        "task_dir": str(task_dir),
        "iterations_requested": args.iterations,
        "stop_at": stop_at.strftime("%Y-%m-%d %H:%M:%S") if stop_at else None,
        "min_start_seconds": args.min_start_seconds,
        "stopped_by_time": False,
        "stop_reason": None,
        "remote_record_root": args.remote_record_root,
        "records_per_dir": args.records_per_dir,
        "task_remote_dir_name": args.task_remote_dir_name,
        "expected_file_bytes": args.expected_file_bytes,
        "ports": {
            "csk_log": f"{args.csk_port}@{args.csk_baud}",
            "host": f"{args.host_port}@{args.host_baud}",
            "power": f"{args.power_port}@{args.power_baud}",
        },
        "logs": {
            "tool_log": str(tool_log),
            "csk_log": str(csk_log),
            "host_log": str(host_log),
            "power_log": str(power_log),
        },
        "iterations": [],
    }

    csk = once.ContinuousSerial(f"{args.csk_port}-CSK", args.csk_port, args.csk_baud, csk_log, log_lock)
    host = once.ContinuousSerial(f"{args.host_port}-HOST", args.host_port, args.host_baud, host_log, log_lock)
    fatal_errors: list[str] = []
    try:
        ports = once.available_ports()
        missing = [port for port in (args.csk_port.upper(), args.host_port.upper(), args.power_port.upper()) if port not in ports]
        if missing:
            raise RuntimeError(f"missing serial ports: {missing}; available={sorted(ports)}")
        csk.start()
        host.start()
        time.sleep(2.0)
        for index in range(1, args.iterations + 1):
            if stop_at is not None:
                remaining = (stop_at - datetime.now()).total_seconds()
                if remaining <= 0:
                    summary["stopped_by_time"] = True
                    summary["stop_reason"] = f"stop_at reached before iteration {index}"
                    once.append_log(tool_log, log_lock, f"[{once.now_text()}] {summary['stop_reason']}\n")
                    print(summary["stop_reason"], flush=True)
                    break
                if remaining < args.min_start_seconds:
                    summary["stopped_by_time"] = True
                    summary["stop_reason"] = (
                        f"remaining {remaining:.1f}s is less than min_start_seconds "
                        f"{args.min_start_seconds:.1f}s before iteration {index}"
                    )
                    once.append_log(tool_log, log_lock, f"[{once.now_text()}] {summary['stop_reason']}\n")
                    print(summary["stop_reason"], flush=True)
                    break
            print(f"第 {index}/{args.iterations} 次开始", flush=True)
            iteration = run_iteration(index, args, csk, host, tool_log, csk_log, power_log, log_lock)
            summary["iterations"].append(iteration)
            append_err_record(err_path, index, iteration.get("remote_pcm", ""), iteration.get("errors", []))
            ok_count = sum(1 for item in summary["iterations"] if item.get("ok"))
            summary["ok_count"] = ok_count
            summary["fail_count"] = len(summary["iterations"]) - ok_count
            summary["remote_bucket_dirs"] = args.bucket_dirs
            summary["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            completed_all = len(summary["iterations"]) == args.iterations
            summary["ok"] = summary["fail_count"] == 0 and (completed_all or summary["stopped_by_time"])
            write_json(summary_path, summary)
            size = iteration.get("remote_check", {}).get("size_bytes")
            delta = None if size is None else int(size) - int(args.expected_file_bytes)
            status = "PASS" if iteration.get("ok") else "FAIL"
            print(
                f"第 {index}/{args.iterations} 次结束 {status} "
                f"file={iteration.get('remote_pcm')} size={size} expected={args.expected_file_bytes} "
                f"delta={delta} attempts={len(iteration.get('attempts', []))} errors={iteration.get('errors', [])}",
                flush=True,
            )
            if index < args.iterations:
                time.sleep(2.0)
    except Exception as exc:
        fatal_errors.append(str(exc))
        once.append_log(tool_log, log_lock, f"[{once.now_text()}] FATAL {exc}\n")
    finally:
        summary["serial_logger"] = {
            "csk_port": args.csk_port,
            "csk_errors": csk.errors,
            "csk_open_count": csk.open_count,
            "csk_disconnect_count": csk.disconnect_count,
            "host_port": args.host_port,
            "host_errors": host.errors,
            "host_open_count": host.open_count,
            "host_disconnect_count": host.disconnect_count,
        }
        csk.stop()
        host.stop()

    if fatal_errors:
        summary["fatal_errors"] = fatal_errors
        append_err_record(err_path, 0, "(fatal)", fatal_errors)
    ok_count = sum(1 for item in summary["iterations"] if item.get("ok"))
    summary["ok_count"] = ok_count
    summary["fail_count"] = len(summary["iterations"]) - ok_count
    summary["remote_bucket_dirs"] = args.bucket_dirs
    completed_all = len(summary["iterations"]) == args.iterations
    summary["ok"] = not fatal_errors and summary["fail_count"] == 0 and (completed_all or summary["stopped_by_time"])
    summary["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    write_json(summary_path, summary)
    print(
        json.dumps(
            {
                "task_dir": str(task_dir),
                "ok": summary["ok"],
                "ok_count": summary["ok_count"],
                "fail_count": summary["fail_count"],
                "remote_bucket_dirs": args.bucket_dirs,
                "fatal_errors": fatal_errors,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
