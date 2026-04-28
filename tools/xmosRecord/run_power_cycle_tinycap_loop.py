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


def load_flow_module():
    module_path = Path(__file__).resolve().with_name("run_power_cycle_tinycap_once.py")
    spec = importlib.util.spec_from_file_location("power_cycle_tinycap_once", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load module: {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


flow = load_flow_module()
once = flow.once


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def append_err_record(path: Path, iteration: int, remote_pcm: str, errors: list[str]) -> None:
    if not errors:
        return
    line = f"iteration={iteration}\t{remote_pcm}\t" + "; ".join(errors) + "\n"
    with path.open("a", encoding="utf-8", errors="replace") as file_obj:
        file_obj.write(line)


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


def parse_size_from_text(text: str, remote_pcm: str) -> int | None:
    size = flow.parse_size(text, remote_pcm)
    if size is not None:
        return size
    filename = remote_pcm.rstrip("/").rsplit("/", 1)[-1]
    best: int | None = None
    for line in text.replace("\r", "\n").splitlines():
        if filename not in line:
            continue
        wc_match = flow.re.match(r"\s*(\d+)\s+" + flow.re.escape(filename), line)
        if wc_match:
            best = max(best or 0, int(wc_match.group(1)))
            continue
        ls_match = flow.re.search(
            r"\s(\d+)\s+\d{4}-\d{2}-\d{2}\s+\d{1,2}:\d{2}\s+" + flow.re.escape(filename),
            line,
        )
        if ls_match:
            best = max(best or 0, int(ls_match.group(1)))
    return best


def enter_root_shell(host: Any, tag: str) -> dict[str, Any]:
    marker = f"ROOT_READY_{tag}"
    since = time.monotonic()
    su_ok = host.write_line("su 0")
    time.sleep(0.8)
    marker_ok, text, marker_seen = flow.host_command_with_marker(host, f"id; echo {marker}", marker, timeout=5.0)
    combined = host.text_since(since) + text
    root_seen = "uid=0" in combined or "uid=0(root)" in combined
    return {
        "ok": su_ok and marker_ok and marker_seen and root_seen,
        "su_write_ok": su_ok,
        "marker_write_ok": marker_ok,
        "marker_seen": marker_seen,
        "root_seen": root_seen,
        "detail_tail": combined[-1500:],
    }


def run_capture_sequence_root_shell(
    host: Any,
    tool_log: Path,
    log_lock: threading.Lock,
    remote_dir: str,
    remote_pcm: str,
    host_audio_path: str,
    tinycap_extra: str,
    record_seconds: float,
    check_delay: float,
    auto_stop: bool,
) -> dict[str, Any]:
    filename = remote_pcm.rstrip("/").rsplit("/", 1)[-1]
    mode = "root_shell"
    cd_marker = "RECORD_DIR_READY_" + datetime.now().strftime("%Y%m%d%H%M%S")
    mkdir_command = f"mkdir -p {remote_dir}; cd {remote_dir}; pwd; echo {cd_marker}"
    play_command = f"tinyplay {host_audio_path} &"
    tinycap_command = f"tinycap {filename} {tinycap_extra}"

    once.append_log(tool_log, log_lock, f"[{once.now_text()}] capture sequence mode={mode} remote_pcm={remote_pcm}\n")
    mkdir_ok, mkdir_text, mkdir_marker_ok = flow.host_command_with_marker(host, mkdir_command, cd_marker, timeout=5.0)
    play_ok, play_text = flow.host_command(host, play_command, timeout=1.0)

    cap_since = time.monotonic()
    cap_ok = host.write_line(tinycap_command)
    cap_started = host.wait_for_text("Capturing sample:", timeout=min(15.0, check_delay), since=cap_since)
    cap_text = host.text_since(cap_since)
    elapsed_after_command = time.monotonic() - cap_since
    sleep_seconds = max(0.0, check_delay - elapsed_after_command) if auto_stop else record_seconds
    once.append_log(
        tool_log,
        log_lock,
        (
            f"[{once.now_text()}] tinycap started={cap_started.ok}; "
            f"auto_stop={auto_stop}; wait {sleep_seconds:.1f}s more "
            f"({check_delay:.1f}s after command) before check\n"
        ),
    )
    time.sleep(sleep_seconds)
    if auto_stop:
        ctrl_ok = True
        stop_text = host.text_since(cap_since)
    else:
        ctrl_ok, stop_text = flow.send_ctrl_c(host)

    combined = mkdir_text + play_text + cap_text + stop_text
    return {
        "mode": mode,
        "record_seconds": record_seconds,
        "check_delay": check_delay,
        "auto_stop": auto_stop,
        "mkdir_command": mkdir_command,
        "play_command": play_command,
        "tinycap_command": tinycap_command,
        "mkdir_write_ok": mkdir_ok,
        "mkdir_marker_ok": mkdir_marker_ok,
        "play_write_ok": play_ok,
        "tinycap_write_ok": cap_ok,
        "ctrl_c_write_ok": ctrl_ok,
        "capturing_seen": "Capturing sample:" in combined,
        "playing_seen": "Playing sample:" in combined,
        "captured_frames_seen": "Captured" in stop_text,
        "permission_issue_seen": any(token in combined for token in ("Permission denied", "Unable to open file", "Must be root")),
        "detail_tail": combined[-2000:],
    }


def check_remote_pcm_root_shell(host: Any, remote_pcm: str, expected_bytes: int, tolerance: float) -> dict[str, Any]:
    remote_dir, filename = remote_pcm.rstrip("/").rsplit("/", 1)
    marker = "RC_" + datetime.now().strftime("%H%M%S")
    commands = [f"cd {remote_dir}", f"ls -l {filename}", f"wc -c {filename}", f"echo {marker}"]
    since = time.monotonic()
    write_ok = True
    for command in commands[:-1]:
        ok, _ = flow.host_command(host, command, timeout=1.0)
        write_ok = write_ok and ok
    ok, _, marker_ok = flow.host_command_with_marker(host, commands[-1], marker, timeout=8.0)
    write_ok = write_ok and ok
    text = host.text_since(since)
    size_bytes = parse_size_from_text(text, remote_pcm)
    low = int(expected_bytes * (1.0 - tolerance))
    high = int(expected_bytes * (1.0 + tolerance))
    size_ok = size_bytes is not None and low <= size_bytes <= high
    return {
        "mode": "root_shell",
        "commands": commands,
        "write_ok": write_ok,
        "marker_ok": marker_ok,
        "size_bytes": size_bytes,
        "expected_bytes": expected_bytes,
        "tolerance": tolerance,
        "accepted_range": [low, high],
        "size_ok": size_ok,
        "detail_tail": text[-2000:],
    }


def copy_remote_records_root_shell(
    host: Any,
    tool_log: Path,
    log_lock: threading.Lock,
    dest_root: str,
    dir_name: str,
) -> dict[str, Any]:
    marker = "COPY_DONE_" + datetime.now().strftime("%H%M%S")
    dest_root = dest_root.rstrip("/")
    commands = [
        f"mkdir -p {dest_root}",
        f"cd {dest_root}",
        f"mkdir -p {dir_name}",
        f"cd {dir_name}",
        f"cp /data/record/*.pcm .; sync; echo {marker}",
        "ls -1 *.pcm 2>/dev/null | wc -l",
        "du -sh .",
    ]
    once.append_log(
        tool_log,
        log_lock,
        f"[{once.now_text()}] copy remote records to {dest_root}/{dir_name}\n",
    )
    since = time.monotonic()
    write_ok = True
    marker_ok = False
    for command in commands:
        if command.startswith("cp "):
            ok, _, marker_ok = flow.host_command_with_marker(host, command, marker, timeout=900.0)
            write_ok = write_ok and ok
        else:
            ok, _ = flow.host_command(host, command, timeout=2.0)
            write_ok = write_ok and ok
    text = host.text_since(since)
    return {
        "ok": write_ok and marker_ok and "No such file" not in text and "Read-only file system" not in text,
        "dest": f"{dest_root}/{dir_name}",
        "commands": commands,
        "write_ok": write_ok,
        "marker_ok": marker_ok,
        "detail_tail": text[-3000:],
    }


def run_iteration(
    index: int,
    args: argparse.Namespace,
    csk: Any,
    host: Any,
    tool_log: Path,
    power_log: Path,
    log_lock: threading.Lock,
) -> dict[str, Any]:
    tag = datetime.now().strftime("%Y%m%d%H%M%S")
    remote_pcm = f"{args.remote_dir.rstrip('/')}/{tag}.pcm"
    expected_bytes = int(args.sample_rate * args.channels * (args.bits // 8) * args.record_seconds)
    errors: list[str] = []
    result: dict[str, Any] = {
        "iteration": index,
        "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "tag": tag,
        "remote_pcm": remote_pcm,
        "record_seconds": args.record_seconds,
        "check_delay_s": args.check_delay,
        "expected_bytes": expected_bytes,
        "expected_file_bytes": args.expected_file_bytes,
    }
    once.append_log(
        tool_log,
        log_lock,
        (
            f"\n[{once.now_text()}] ===== iteration {index}/{args.iterations} start =====\n"
            f"[{once.now_text()}] remote_pcm={remote_pcm}\n"
        ),
    )
    append_record_tag(args.csk_log_path, log_lock, index, args.iterations, remote_pcm)
    try:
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
            tag=tag,
        )
        result["power_cycle"] = power_result
        if not power_result["ok"]:
            errors.append("power cycle failed after full off+on retries")
            raise RuntimeError(errors[-1])

        once.append_log(tool_log, log_lock, f"[{once.now_text()}] power-cycle ok; stable wait {args.stable_wait}s\n")
        time.sleep(args.stable_wait)

        serial_marker = f"SERIAL_READY_{tag}"
        _, serial_text, serial_ok = flow.host_command_with_marker(host, f"echo {serial_marker}", serial_marker, timeout=4.0)
        result["host_serial_ready"] = {"ok": serial_ok, "detail_tail": serial_text[-1000:]}
        if not serial_ok:
            errors.append(f"{args.host_port} serial echo failed after boot")

        root_shell = enter_root_shell(host, tag)
        result["root_shell"] = root_shell
        if not root_shell["ok"]:
            errors.append("failed to enter root shell with su 0")

        middleware_marker = f"MIDDLEWARE_STOPPED_{tag}"
        middleware_command = f"stop iflytek_audio_middleware; echo {middleware_marker}"
        _, middleware_text, middleware_marker_ok = flow.host_command_with_marker(
            host,
            middleware_command,
            middleware_marker,
            timeout=5.0,
        )
        result["stop_iflytek_audio_middleware"] = {
            "command": middleware_command,
            "mode": "root_shell",
            "marker_ok": middleware_marker_ok,
            "detail_tail": middleware_text[-1500:],
        }
        if not middleware_marker_ok:
            errors.append("stop iflytek_audio_middleware marker not returned")
        else:
            once.append_log(
                tool_log,
                log_lock,
                f"[{once.now_text()}] middleware stopped; wait {args.after_stop_wait}s before audio commands\n",
            )
            time.sleep(args.after_stop_wait)

        file_ready = flow.wait_for_remote_path(
            host=host,
            file_path=args.host_audio_path,
            tag=tag,
            timeout=args.host_file_timeout,
            tool_log=tool_log,
            lock=log_lock,
            use_root=False,
        )
        result["host_audio_file"] = file_ready
        if not file_ready["ok"]:
            errors.append(f"host audio file not ready: {args.host_audio_path}")

        if not errors:
            if args.shell_first:
                sequence = flow.run_capture_sequence(
                    host=host,
                    tool_log=tool_log,
                    log_lock=log_lock,
                    remote_dir=args.remote_dir,
                    remote_pcm=remote_pcm,
                    play_command=args.play_command,
                    tinycap_extra=args.tinycap_extra,
                    duration=args.record_seconds,
                    use_root=False,
                )
                remote_check = flow.check_remote_pcm(host, remote_pcm, expected_bytes, args.size_tolerance, use_root=False)
            else:
                sequence = run_capture_sequence_root_shell(
                    host=host,
                    tool_log=tool_log,
                    log_lock=log_lock,
                    remote_dir=args.remote_dir,
                    remote_pcm=remote_pcm,
                    host_audio_path=args.host_audio_path,
                    tinycap_extra=args.tinycap_extra,
                    record_seconds=args.record_seconds,
                    check_delay=args.check_delay,
                    auto_stop=args.auto_stop,
                )
                remote_check = check_remote_pcm_root_shell(host, remote_pcm, expected_bytes, args.size_tolerance)
            result["sequence"] = sequence
            result["remote_check"] = remote_check

            if args.shell_first and (sequence["permission_issue_seen"] or not remote_check["size_ok"]):
                retry_pcm = f"{args.remote_dir.rstrip('/')}/{tag}_su.pcm"
                once.append_log(tool_log, log_lock, f"[{once.now_text()}] retry sequence with su 0; remote_pcm={retry_pcm}\n")
                retry_sequence = flow.run_capture_sequence(
                    host=host,
                    tool_log=tool_log,
                    log_lock=log_lock,
                    remote_dir=args.remote_dir,
                    remote_pcm=retry_pcm,
                    play_command=args.play_command,
                    tinycap_extra=args.tinycap_extra,
                    duration=args.record_seconds,
                    use_root=True,
                )
                retry_check = flow.check_remote_pcm(host, retry_pcm, expected_bytes, args.size_tolerance, use_root=True)
                result["root_retry"] = {
                    "sequence": retry_sequence,
                    "remote_check": retry_check,
                    "remote_pcm": retry_pcm,
                }
                if retry_check["size_ok"]:
                    remote_pcm = retry_pcm
                    result["remote_pcm"] = remote_pcm
                    result["remote_check"] = retry_check
                    sequence = retry_sequence
                    remote_check = retry_check

            detail_tail = sequence.get("detail_tail", "")
            if not sequence.get("playing_seen"):
                errors.append("tinyplay did not report Playing sample")
            if not sequence.get("capturing_seen"):
                errors.append("tinycap did not report Capturing sample")
            if "Device or resource busy" in detail_tail:
                errors.append("tinycap PCM device busy")
            if "Unable to create file" in detail_tail:
                errors.append("tinycap unable to create remote PCM")
            if not remote_check.get("marker_ok"):
                errors.append("remote file check marker not returned")
            if remote_check.get("size_bytes") is None:
                errors.append(f"could not parse remote file size for {remote_pcm}")
            elif not remote_check.get("size_ok"):
                errors.append(
                    f"remote file size {remote_check.get('size_bytes')} outside expected range {remote_check.get('accepted_range')}"
                )
            if args.expected_file_bytes and remote_check.get("size_bytes") is not None:
                size_delta = int(remote_check["size_bytes"]) - int(args.expected_file_bytes)
                remote_check["expected_file_bytes"] = args.expected_file_bytes
                remote_check["expected_file_delta"] = size_delta
                remote_check["expected_file_size_ok"] = abs(size_delta) <= args.expected_file_tolerance_bytes
                if not remote_check["expected_file_size_ok"]:
                    errors.append(
                        "remote file size "
                        f"{remote_check.get('size_bytes')} differs from fixed expected "
                        f"{args.expected_file_bytes} by {size_delta} bytes"
                    )
    except Exception as exc:
        if str(exc) not in errors:
            errors.append(str(exc))
        once.append_log(tool_log, log_lock, f"[{once.now_text()}] iteration {index} ERROR {exc}\n")

    deduped_errors: list[str] = []
    for error in errors:
        if error and error not in deduped_errors:
            deduped_errors.append(error)
    result["ok"] = not deduped_errors
    result["errors"] = deduped_errors
    result["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    once.append_log(
        tool_log,
        log_lock,
        f"[{once.now_text()}] ===== iteration {index}/{args.iterations} finished ok={result['ok']} errors={deduped_errors} =====\n",
    )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Run power-cycle + tinyplay + tinycap validation loop with continuous serial logs.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--task-name", default=None)
    parser.add_argument("--iterations", type=int, default=3)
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
    parser.add_argument("--tinycap-extra", default="-d 0 -c 8 -r 48000 -b 16 -p 512 -T 50")
    parser.add_argument("--record-seconds", type=float, default=50.0)
    parser.add_argument("--check-delay", type=float, default=55.0)
    parser.add_argument("--sample-rate", type=int, default=48000)
    parser.add_argument("--channels", type=int, default=8)
    parser.add_argument("--bits", type=int, default=16)
    parser.add_argument("--expected-file-bytes", type=int, default=38404140)
    parser.add_argument("--expected-file-tolerance-bytes", type=int, default=0)
    parser.add_argument("--auto-stop", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--size-tolerance", type=float, default=0.08)
    parser.add_argument("--after-stop-wait", type=float, default=3.0)
    parser.add_argument("--shell-first", action="store_true", help="Try non-root playback/capture before root retry.")
    parser.add_argument("--copy-after", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--copy-dest-root", default="/mnt/media_rw/sda1/record")
    parser.add_argument("--copy-dir-name", default=None)
    args = parser.parse_args()

    root = Path(args.root).resolve()
    task_name = args.task_name or f"task_{datetime.now().strftime('%Y%m%d_%H%M%S')}_power_tinycap_loop"
    task_dir = root / "record" / task_name
    task_dir.mkdir(parents=True, exist_ok=True)
    tool_log = task_dir / "tool.log"
    csk_log = task_dir / f"{once.safe_log_component(args.csk_port)}_CSK算法日志.log"
    host_log = task_dir / f"{once.safe_log_component(args.host_port)}_上位机播音串口.log"
    power_log = task_dir / f"{once.safe_log_component(args.power_port)}_上下电控制串口.log"
    summary_path = task_dir / "summary.json"
    err_path = task_dir / "errRecord.txt"
    log_lock = threading.Lock()
    args.csk_log_path = csk_log

    if err_path.exists():
        err_path.unlink()
    tool_log.write_text(
        "bootship power-cycle tinycap loop task\n"
        f"started={once.now_text()}\n"
        f"iterations={args.iterations}\n",
        encoding="utf-8",
    )
    csk_log.write_text(f"CSK algorithm log\nport={args.csk_port}@{args.csk_baud}\nstarted={once.now_text()}\n", encoding="utf-8")
    host_log.write_text(f"Host serial log\nport={args.host_port}@{args.host_baud}\nstarted={once.now_text()}\n", encoding="utf-8")
    power_log.write_text(f"Power control serial log\nport={args.power_port}@{args.power_baud}\nstarted={once.now_text()}\n", encoding="utf-8")

    summary: dict[str, Any] = {
        "task_dir": str(task_dir),
        "iterations_requested": args.iterations,
        "record_seconds": args.record_seconds,
        "check_delay_s": args.check_delay,
        "expected_bytes": int(args.sample_rate * args.channels * (args.bits // 8) * args.record_seconds),
        "expected_file_bytes": args.expected_file_bytes,
        "expected_file_tolerance_bytes": args.expected_file_tolerance_bytes,
        "audio": {
            "host_audio_path": args.host_audio_path,
            "tinycap_extra": args.tinycap_extra,
            "sample_rate": args.sample_rate,
            "channels": args.channels,
            "bits": args.bits,
            "auto_stop": args.auto_stop,
        },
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
            print(f"第 {index}/{args.iterations} 次开始", flush=True)
            iteration = run_iteration(index, args, csk, host, tool_log, power_log, log_lock)
            summary["iterations"].append(iteration)
            append_err_record(err_path, index, iteration.get("remote_pcm", ""), iteration.get("errors", []))
            ok_count = sum(1 for item in summary["iterations"] if item.get("ok"))
            summary["ok_count"] = ok_count
            summary["fail_count"] = len(summary["iterations"]) - ok_count
            summary["ok"] = summary["fail_count"] == 0 and len(summary["iterations"]) == args.iterations
            summary["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            write_json(summary_path, summary)
            size_bytes = iteration.get("remote_check", {}).get("size_bytes")
            fixed_expected = iteration.get("remote_check", {}).get("expected_file_bytes") or args.expected_file_bytes
            delta = None if size_bytes is None or fixed_expected is None else int(size_bytes) - int(fixed_expected)
            status = "PASS" if iteration["ok"] else "FAIL"
            print(
                (
                    f"第 {index}/{args.iterations} 次结束 {status} "
                    f"file={iteration.get('remote_pcm')} size={size_bytes} "
                    f"expected={fixed_expected} delta={delta} "
                    f"errors={iteration.get('errors', [])}"
                ),
                flush=True,
            )
            print(
                json.dumps(
                    {
                        "task_dir": str(task_dir),
                        "iteration": index,
                        "ok": iteration["ok"],
                        "remote_pcm": iteration.get("remote_pcm"),
                        "size_bytes": iteration.get("remote_check", {}).get("size_bytes"),
                        "errors": iteration.get("errors", []),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            if index < args.iterations:
                time.sleep(2.0)
        if args.copy_after:
            copy_dir_name = args.copy_dir_name or datetime.now().strftime("%Y%m%d%H%M%S")
            copy_result = copy_remote_records_root_shell(
                host=host,
                tool_log=tool_log,
                log_lock=log_lock,
                dest_root=args.copy_dest_root,
                dir_name=copy_dir_name,
            )
            summary["copy_remote_records"] = copy_result
            write_json(summary_path, summary)
            print(
                json.dumps(
                    {
                        "copy_remote_records": copy_result.get("ok"),
                        "dest": copy_result.get("dest"),
                        "marker_ok": copy_result.get("marker_ok"),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            if not copy_result.get("ok"):
                fatal_errors.append(f"copy remote records failed: {copy_result.get('dest')}")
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
    ok_count = sum(1 for item in summary["iterations"] if item.get("ok"))
    summary["ok_count"] = ok_count
    summary["fail_count"] = len(summary["iterations"]) - ok_count
    summary["ok"] = not fatal_errors and summary["fail_count"] == 0 and len(summary["iterations"]) == args.iterations
    summary["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    write_json(summary_path, summary)
    if fatal_errors:
        append_err_record(err_path, 0, "(fatal)", fatal_errors)
    print(
        json.dumps(
            {
                "task_dir": str(task_dir),
                "ok": summary["ok"],
                "ok_count": summary["ok_count"],
                "fail_count": summary["fail_count"],
                "fatal_errors": fatal_errors,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
