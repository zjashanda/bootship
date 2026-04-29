#!/usr/bin/env python3
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any


def load_once_module():
    module_path = Path(__file__).resolve().with_name("run_power_cycle_record_once.py")
    spec = importlib.util.spec_from_file_location("power_cycle_record_once", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load module: {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


once = load_once_module()


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def append_err_record(path: Path, remote_pcm: str, errors: list[str]) -> None:
    if errors:
        path.write_text(remote_pcm + "\t" + "; ".join(errors) + "\n", encoding="utf-8")
    elif path.exists():
        path.unlink()


def shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def root_wrap(command: str) -> str:
    return "su 0 sh -c " + shell_quote(command)


def parse_size(check_text: str, pcm_path: str) -> int | None:
    best: int | None = None
    for line in check_text.replace("\r", "\n").splitlines():
        if pcm_path not in line:
            continue
        wc_match = re.match(r"\s*(\d+)\s+" + re.escape(pcm_path), line)
        if wc_match:
            best = max(best or 0, int(wc_match.group(1)))
            continue
        ls_match = re.search(r"\s(\d+)\s+\d{4}-\d{2}-\d{2}\s+\d{1,2}:\d{2}\s+" + re.escape(pcm_path), line)
        if ls_match:
            best = max(best or 0, int(ls_match.group(1)))
    return best


def host_command(host: Any, command: str, timeout: float = 1.0) -> tuple[bool, str]:
    since = time.monotonic()
    ok = host.write_line(command)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.1)
    return ok, host.text_since(since)


def host_command_with_marker(host: Any, command: str, marker: str, timeout: float) -> tuple[bool, str, bool]:
    since = time.monotonic()
    ok = host.write_line(command)
    marker_result = host.wait_for_text(marker, timeout=timeout, since=since)
    return ok, host.text_since(since), marker_result.ok


def send_ctrl_c(host: Any, label: str = "Ctrl+C") -> tuple[bool, str]:
    since = time.monotonic()
    try:
        with host.io_lock:
            if host.ser is None or not host.ser.is_open:
                raise RuntimeError("serial is not open")
            host.ser.write(b"\x03")
            host.ser.flush()
        host._log_event(f">>> {label}")
        time.sleep(3.0)
        return True, host.text_since(since)
    except Exception as exc:
        host.errors.append(f"write failed for {label!r}: {exc}")
        host._log_event(f"write failed for {label!r}: {exc}")
        return False, host.text_since(since)


def run_capture_sequence(
    host: Any,
    tool_log: Path,
    log_lock: threading.Lock,
    remote_dir: str,
    remote_pcm: str,
    play_command: str,
    tinycap_extra: str,
    duration: float,
    use_root: bool,
) -> dict[str, Any]:
    mode = "root" if use_root else "shell"
    mkdir_cmd = root_wrap(f"mkdir -p {remote_dir}") if use_root else f"mkdir -p {remote_dir}"
    play_cmd = root_wrap(play_command) if use_root else play_command
    tinycap_cmd_plain = f"tinycap {remote_pcm} {tinycap_extra}"
    tinycap_cmd = root_wrap(tinycap_cmd_plain) if use_root else tinycap_cmd_plain

    once.append_log(tool_log, log_lock, f"[{once.now_text()}] capture sequence mode={mode} remote_pcm={remote_pcm}\n")
    mkdir_ok, mkdir_text = host_command(host, mkdir_cmd, timeout=1.0)
    play_ok, play_text = host_command(host, play_cmd, timeout=0.8)
    cap_ok, cap_text = host_command(host, tinycap_cmd, timeout=1.0)
    once.append_log(tool_log, log_lock, f"[{once.now_text()}] tinycap running for {duration:.1f}s\n")
    time.sleep(duration)
    ctrl_ok, stop_text = send_ctrl_c(host)

    combined = mkdir_text + play_text + cap_text + stop_text
    return {
        "mode": mode,
        "mkdir_command": mkdir_cmd,
        "play_command": play_cmd,
        "tinycap_command": tinycap_cmd,
        "mkdir_write_ok": mkdir_ok,
        "play_write_ok": play_ok,
        "tinycap_write_ok": cap_ok,
        "ctrl_c_write_ok": ctrl_ok,
        "capturing_seen": "Capturing sample:" in combined,
        "playing_seen": "Playing sample:" in combined,
        "captured_frames_seen": "Captured" in stop_text,
        "permission_issue_seen": any(token in combined for token in ("Permission denied", "Unable to open file")),
        "detail_tail": combined[-2000:],
    }


def wait_for_remote_path(
    host: Any,
    file_path: str,
    tag: str,
    timeout: float,
    tool_log: Path,
    lock: threading.Lock,
    use_root: bool,
) -> dict[str, Any]:
    mode = "root" if use_root else "shell"
    marker = f"FILE_READY_{tag}"
    command_plain = f"ls -l {file_path}; echo {marker}"
    command = root_wrap(command_plain) if use_root else command_plain
    deadline = time.monotonic() + timeout
    attempt = 0
    last_text = ""
    while time.monotonic() < deadline:
        attempt += 1
        since = time.monotonic()
        host.write_line(command)
        marker_result = host.wait_for_text(marker, timeout=3.0, since=since)
        text = host.text_since(since)
        last_text = text[-1000:]
        exists = file_path in text and "No such file" not in text and "not found" not in text
        once.append_log(
            tool_log,
            lock,
            (
                f"[{once.now_text()}] remote path check mode={mode} attempt={attempt} "
                f"marker={marker_result.ok} exists={exists} path={file_path}\n"
            ),
        )
        if marker_result.ok and exists:
            return {
                "ok": True,
                "mode": mode,
                "command": command,
                "attempts": attempt,
                "detail": f"{file_path} exists",
            }
        time.sleep(2.0)
    return {
        "ok": False,
        "mode": mode,
        "command": command,
        "attempts": attempt,
        "detail": f"{file_path} not ready",
        "last_text": last_text,
    }


def check_remote_pcm(host: Any, remote_pcm: str, expected_bytes: int, tolerance: float, use_root: bool) -> dict[str, Any]:
    marker = "RECORD_CHECK_" + datetime.now().strftime("%Y%m%d%H%M%S")
    mode = "root" if use_root else "shell"
    command_plain = f"ls -l {remote_pcm}; wc -c {remote_pcm}; echo {marker}"
    command = root_wrap(command_plain) if use_root else command_plain
    _, text, marker_ok = host_command_with_marker(host, command, marker, timeout=6.0)
    size_bytes = parse_size(text, remote_pcm)
    low = int(expected_bytes * (1.0 - tolerance))
    high = int(expected_bytes * (1.0 + tolerance))
    size_ok = size_bytes is not None and low <= size_bytes <= high
    return {
        "mode": mode,
        "command": command,
        "marker_ok": marker_ok,
        "size_bytes": size_bytes,
        "expected_bytes": expected_bytes,
        "tolerance": tolerance,
        "accepted_range": [low, high],
        "size_ok": size_ok,
        "detail_tail": text[-2000:],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Power-cycle, verify serial boot, tinyplay, tinycap on device, and check remote PCM size.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--task-name", default=None)
    parser.add_argument("--csk-port", default=once.CSK_PORT)
    parser.add_argument("--csk-baud", type=int, default=once.CSK_BAUD)
    parser.add_argument("--host-port", default=once.HOST_PORT)
    parser.add_argument("--host-baud", type=int, default=once.HOST_BAUD)
    parser.add_argument("--power-port", default=once.POWER_PORT)
    parser.add_argument("--power-baud", type=int, default=once.POWER_BAUD)
    parser.add_argument("--max-power-retries", type=int, default=3)
    parser.add_argument("--off-wait", type=float, default=2.0)
    parser.add_argument("--power-read-seconds", type=float, default=2.0)
    parser.add_argument("--boot-timeout", type=float, default=90.0)
    parser.add_argument("--stable-wait", type=float, default=10.0)
    parser.add_argument("--remote-dir", default="/data/record")
    parser.add_argument("--host-audio-path", default="/data/sao40s.wav")
    parser.add_argument("--host-file-timeout", type=float, default=120.0)
    parser.add_argument("--play-command", default="tinyplay /data/sao40s.wav &")
    parser.add_argument("--tinycap-extra", default="-d 0 -c 8 -r 16000 -b 16 -p 512 -T 50")
    parser.add_argument("--duration", type=float, default=50.0)
    parser.add_argument("--size-tolerance", type=float, default=0.08)
    parser.add_argument("--after-stop-wait", type=float, default=3.0)
    parser.add_argument("--shell-first", action="store_true", help="Try non-root playback/capture before root retry.")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    task_name = args.task_name or f"task_{datetime.now().strftime('%Y%m%d_%H%M%S')}_power_tinycap_once"
    task_dir = root / "record" / task_name
    task_dir.mkdir(parents=True, exist_ok=True)
    tool_log = task_dir / "tool.log"
    csk_log = task_dir / f"{once.safe_log_component(args.csk_port)}_CSK算法日志.log"
    host_log = task_dir / f"{once.safe_log_component(args.host_port)}_上位机播音串口.log"
    power_log = task_dir / f"{once.safe_log_component(args.power_port)}_上下电控制串口.log"
    summary_path = task_dir / "summary.json"
    err_path = task_dir / "errRecord.txt"
    log_lock = threading.Lock()

    remote_timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    remote_pcm = f"{args.remote_dir.rstrip('/')}/{remote_timestamp}.pcm"
    expected_bytes = int(16000 * 8 * 2 * args.duration)
    errors: list[str] = []
    summary: dict[str, Any] = {
        "task_dir": str(task_dir),
        "remote_pcm": remote_pcm,
        "duration_s": args.duration,
        "expected_bytes": expected_bytes,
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
    }
    tool_log.write_text(
        "bootship power-cycle tinycap task\n"
        f"started={once.now_text()}\n"
        f"remote_pcm={remote_pcm}\n",
        encoding="utf-8",
    )
    csk_log.write_text(f"CSK algorithm log\nport={args.csk_port}@{args.csk_baud}\nstarted={once.now_text()}\n", encoding="utf-8")
    host_log.write_text(f"Host serial log\nport={args.host_port}@{args.host_baud}\nstarted={once.now_text()}\n", encoding="utf-8")
    power_log.write_text(f"Power control serial log\nport={args.power_port}@{args.power_baud}\nstarted={once.now_text()}\n", encoding="utf-8")

    csk = once.ContinuousSerial(f"{args.csk_port}-CSK", args.csk_port, args.csk_baud, csk_log, log_lock)
    host = once.ContinuousSerial(f"{args.host_port}-HOST", args.host_port, args.host_baud, host_log, log_lock)
    try:
        ports = once.available_ports()
        missing = [port for port in (args.csk_port.upper(), args.host_port.upper(), args.power_port.upper()) if port not in ports]
        if missing:
            raise RuntimeError(f"missing serial ports: {missing}; available={sorted(ports)}")
        csk.start()
        host.start()
        time.sleep(2.0)

        power_result = once.power_cycle_with_retries(
            csk=csk,
            host=host,
            power_port=args.power_port,
            power_baud=args.power_baud,
            serial_log=power_log,
            tool_log=tool_log,
            lock=log_lock,
            max_retries=args.max_power_retries,
            off_wait=args.off_wait,
            command_read_seconds=args.power_read_seconds,
            boot_timeout=args.boot_timeout,
            tag=remote_timestamp,
        )
        summary["power_cycle"] = power_result
        if not power_result["ok"]:
            errors.append("power cycle failed after full off+on retries")
            raise RuntimeError(errors[-1])
        once.append_log(tool_log, log_lock, f"[{once.now_text()}] power-cycle ok; stable wait {args.stable_wait}s\n")
        time.sleep(args.stable_wait)

        serial_marker = f"SERIAL_READY_{remote_timestamp}"
        _, serial_text, serial_ok = host_command_with_marker(host, f"echo {serial_marker}", serial_marker, timeout=4.0)
        summary["host_serial_ready"] = {"ok": serial_ok, "detail_tail": serial_text[-1000:]}
        if not serial_ok:
            errors.append(f"{args.host_port} serial echo failed after boot")

        middleware_marker = f"MIDDLEWARE_STOPPED_{remote_timestamp}"
        middleware_plain = f"stop iflytek_audio_middleware; echo {middleware_marker}"
        middleware_command = root_wrap(middleware_plain)
        _, middleware_text, middleware_marker_ok = host_command_with_marker(
            host,
            middleware_command,
            middleware_marker,
            timeout=5.0,
        )
        summary["stop_iflytek_audio_middleware"] = {
            "command": middleware_command,
            "mode": "root",
            "marker_ok": middleware_marker_ok,
            "detail_tail": middleware_text[-1500:],
        }
        if not middleware_marker_ok:
            errors.append("stop iflytek_audio_middleware marker not returned")
        else:
            once.append_log(tool_log, log_lock, f"[{once.now_text()}] middleware stopped; wait {args.after_stop_wait}s before audio commands\n")
            time.sleep(args.after_stop_wait)

        file_ready = wait_for_remote_path(
            host=host,
            file_path=args.host_audio_path,
            tag=remote_timestamp,
            timeout=args.host_file_timeout,
            tool_log=tool_log,
            lock=log_lock,
            use_root=True,
        )
        summary["host_audio_file"] = file_ready
        if not file_ready["ok"]:
            errors.append(f"host audio file not ready: {args.host_audio_path}")

        if not errors:
            first_use_root = not args.shell_first
            sequence = run_capture_sequence(
                host=host,
                tool_log=tool_log,
                log_lock=log_lock,
                remote_dir=args.remote_dir,
                remote_pcm=remote_pcm,
                play_command=args.play_command,
                tinycap_extra=args.tinycap_extra,
                duration=args.duration,
                use_root=first_use_root,
            )
            summary["sequence"] = sequence
            remote_check = check_remote_pcm(host, remote_pcm, expected_bytes, args.size_tolerance, use_root=first_use_root)
            summary["remote_check"] = remote_check

            if args.shell_first and (sequence["permission_issue_seen"] or not remote_check["size_ok"]):
                retry_pcm = f"{args.remote_dir.rstrip('/')}/{remote_timestamp}_su.pcm"
                once.append_log(tool_log, log_lock, f"[{once.now_text()}] retry sequence with su 0; remote_pcm={retry_pcm}\n")
                retry_sequence = run_capture_sequence(
                    host=host,
                    tool_log=tool_log,
                    log_lock=log_lock,
                    remote_dir=args.remote_dir,
                    remote_pcm=retry_pcm,
                    play_command=args.play_command,
                    tinycap_extra=args.tinycap_extra,
                    duration=args.duration,
                    use_root=True,
                )
                retry_check = check_remote_pcm(host, retry_pcm, expected_bytes, args.size_tolerance, use_root=True)
                summary["root_retry"] = {"sequence": retry_sequence, "remote_check": retry_check, "remote_pcm": retry_pcm}
                if retry_check["size_ok"]:
                    remote_pcm = retry_pcm
                    summary["remote_pcm"] = remote_pcm
                    summary["remote_check"] = retry_check

            remote_check = summary.get("remote_check", {})
            if not remote_check.get("marker_ok"):
                errors.append("remote file check marker not returned")
            if remote_check.get("size_bytes") is None:
                errors.append(f"could not parse remote file size for {remote_pcm}")
            elif not remote_check.get("size_ok"):
                errors.append(
                    f"remote file size {remote_check.get('size_bytes')} outside expected range {remote_check.get('accepted_range')}"
                )
    except Exception as exc:
        if str(exc) not in errors:
            errors.append(str(exc))
        once.append_log(tool_log, log_lock, f"[{once.now_text()}] ERROR {exc}\n")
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

    deduped_errors: list[str] = []
    for error in errors:
        if error and error not in deduped_errors:
            deduped_errors.append(error)
    summary["ok"] = not deduped_errors
    summary["errors"] = deduped_errors
    summary["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    write_json(summary_path, summary)
    append_err_record(err_path, remote_pcm, deduped_errors)
    print(json.dumps({"task_dir": str(task_dir), "ok": summary["ok"], "remote_pcm": remote_pcm, "errors": deduped_errors}, ensure_ascii=False))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
