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


def print_progress(message: str) -> None:
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def dedupe(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value and value not in result:
            result.append(value)
    return result


def append_err_record(err_path: Path, anomalies: list[dict[str, Any]]) -> None:
    if not anomalies:
        if err_path.exists():
            err_path.unlink()
        return
    lines: list[str] = []
    for item in anomalies:
        reasons = "; ".join(item.get("errors") or ["unknown abnormal"])
        lines.append(f"{item.get('index')}\t{item.get('timestamp')}\t{reasons}")
    err_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_iteration(
    index: int,
    args: argparse.Namespace,
    tool_log: Path,
    power_log: Path,
    csk: Any,
    host: Any,
    log_lock: threading.Lock,
) -> dict[str, Any]:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    item: dict[str, Any] = {
        "index": index,
        "timestamp": timestamp,
        "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    errors: list[str] = []
    once.append_log(tool_log, log_lock, f"\n===== playback loop {index:04d}/{args.count} started {once.now_text()} =====\n")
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
            tag=f"{timestamp}_{index:04d}",
        )
        item["power_cycle"] = power_result
        if not power_result["ok"]:
            errors.append("power cycle failed after full off+on retries")
        else:
            once.append_log(
                tool_log,
                log_lock,
                (
                    f"[{once.now_text()}] playback loop {index:04d}: reboot confirmed on "
                    f"{args.csk_port} and {args.host_port}; stable wait {args.stable_wait}s\n"
                ),
            )
            time.sleep(args.stable_wait)

        if power_result["ok"]:
            file_ready = once.wait_for_host_file(
                host=host,
                file_path=args.host_audio_path,
                tag=f"{timestamp}_{index:04d}",
                timeout=args.host_file_timeout,
                tool_log=tool_log,
                lock=log_lock,
            )
            item["host_audio_file"] = file_ready
            if not file_ready["ok"]:
                errors.append(f"host audio file not ready: {args.host_audio_path}")

        if power_result["ok"] and item.get("host_audio_file", {}).get("ok"):
            playback = once.send_playback_with_root_fallback(
                host=host,
                command=args.command,
                timeout=args.playback_timeout,
                tool_log=tool_log,
                lock=log_lock,
            )
            item["playback"] = playback
            if not playback["ok"]:
                errors.append(f"{args.host_port} did not return Playing sample:")

        final_marker = f"FINAL_READY_{timestamp}_{index:04d}"
        final_since = time.monotonic()
        host.write_line(f"echo {final_marker}")
        final_ready = host.wait_for_text(final_marker, timeout=3.0, since=final_since)
        item["final_host_ready"] = {"ok": final_ready.ok, "detail": final_ready.detail}
        if not final_ready.ok:
            errors.append(f"final {args.host_port} echo failed; device may be unresponsive")
    except Exception as exc:
        errors.append(str(exc))
        once.append_log(tool_log, log_lock, f"[{once.now_text()}] playback loop {index:04d} ERROR {exc}\n")

    item["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    item["errors"] = dedupe(errors)
    item["ok"] = not item["errors"]
    if item["ok"]:
        once.append_log(tool_log, log_lock, f"[{once.now_text()}] playback loop {index:04d} PASSED\n")
    else:
        once.append_log(tool_log, log_lock, f"[{once.now_text()}] playback loop {index:04d} FAILED errors={item['errors']}\n")
    return item


def main() -> int:
    parser = argparse.ArgumentParser(description="Run power-cycle plus host playback loops without recording.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--task-name", default=None)
    parser.add_argument("--count", type=int, default=10)
    parser.add_argument("--command", default=once.DEFAULT_COMMAND)
    parser.add_argument("--csk-port", default=once.CSK_PORT)
    parser.add_argument("--csk-baud", type=int, default=once.CSK_BAUD)
    parser.add_argument("--host-port", default=once.HOST_PORT)
    parser.add_argument("--host-baud", type=int, default=once.HOST_BAUD)
    parser.add_argument("--power-port", default=once.POWER_PORT)
    parser.add_argument("--power-baud", type=int, default=once.POWER_BAUD)
    parser.add_argument("--max-power-retries", type=int, default=3)
    parser.add_argument("--off-wait", type=float, default=2.0)
    parser.add_argument("--boot-timeout", type=float, default=90.0)
    parser.add_argument("--stable-wait", type=float, default=10.0)
    parser.add_argument("--power-read-seconds", type=float, default=2.0)
    parser.add_argument("--host-audio-path", default="/data/sao.wav")
    parser.add_argument("--host-file-timeout", type=float, default=120.0)
    parser.add_argument("--playback-timeout", type=float, default=8.0)
    args = parser.parse_args()

    root = Path(args.root).resolve()
    record_dir = root / "record"
    record_dir.mkdir(parents=True, exist_ok=True)
    task_name = args.task_name or f"task_{datetime.now().strftime('%Y%m%d_%H%M%S')}_power_playback_{args.count}"
    task_dir = record_dir / task_name
    task_dir.mkdir(parents=True, exist_ok=True)

    tool_log = task_dir / "tool.log"
    csk_log = task_dir / f"{once.safe_log_component(args.csk_port)}_CSK算法日志.log"
    host_log = task_dir / f"{once.safe_log_component(args.host_port)}_上位机播音串口.log"
    power_log = task_dir / f"{once.safe_log_component(args.power_port)}_上下电控制串口.log"
    summary_path = task_dir / "summary.json"
    anomalies_path = task_dir / "anomalies.json"
    status_path = task_dir / "status.json"
    err_path = task_dir / "errRecord.txt"
    log_lock = threading.Lock()

    tool_log.write_text(
        "bootship power-cycle playback-only loop task\n"
        f"started={once.now_text()}\n"
        f"task={task_name}\n"
        f"count={args.count}\n"
        f"command={args.command}\n",
        encoding="utf-8",
    )
    csk_log.write_text(f"CSK algorithm log\nport={args.csk_port}@{args.csk_baud}\nstarted={once.now_text()}\n", encoding="utf-8")
    host_log.write_text(f"Host playback serial log\nport={args.host_port}@{args.host_baud}\nstarted={once.now_text()}\n", encoding="utf-8")
    power_log.write_text(f"Power control serial log\nport={args.power_port}@{args.power_baud}\nstarted={once.now_text()}\n", encoding="utf-8")

    ports = once.available_ports()
    required_ports = [args.csk_port.upper(), args.host_port.upper(), args.power_port.upper()]
    missing = [port for port in required_ports if port not in ports]

    summary: dict[str, Any] = {
        "task_dir": str(task_dir),
        "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "count_requested": args.count,
        "command": args.command,
        "ports": {
            "csk_log": f"{args.csk_port}@{args.csk_baud}",
            "host_playback": f"{args.host_port}@{args.host_baud}",
            "power_control": f"{args.power_port}@{args.power_baud}",
        },
        "logs": {
            "tool_log": str(tool_log),
            "csk_log": str(csk_log),
            "host_log": str(host_log),
            "power_log": str(power_log),
        },
        "items": [],
        "stop_reason": None,
    }
    write_json(summary_path, summary)
    write_json(
        status_path,
        {
            "running": True,
            "task_dir": str(task_dir),
            "completed": 0,
            "count_requested": args.count,
            "anomaly_count": 0,
            "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        },
    )

    csk = once.ContinuousSerial(f"{args.csk_port}-CSK", args.csk_port, args.csk_baud, csk_log, log_lock)
    host = once.ContinuousSerial(f"{args.host_port}-HOST", args.host_port, args.host_baud, host_log, log_lock)
    exit_code = 0
    print_progress(
        f"START task={task_name} count={args.count} task_dir={task_dir} "
        f"ports={args.csk_port}/{args.host_port}/{args.power_port}"
    )
    try:
        csk.start()
        host.start()
        time.sleep(2.0)
        if missing:
            raise RuntimeError(f"missing serial ports: {missing}; available={sorted(ports)}")
        for index in range(1, args.count + 1):
            item = run_iteration(index, args, tool_log, power_log, csk, host, log_lock)
            summary["items"].append(item)
            anomalies = [entry for entry in summary["items"] if not entry.get("ok")]
            summary["completed"] = len(summary["items"])
            summary["passed"] = len([entry for entry in summary["items"] if entry.get("ok")])
            summary["anomaly_count"] = len(anomalies)
            summary["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            write_json(summary_path, summary)
            write_json(anomalies_path, anomalies)
            append_err_record(err_path, anomalies)
            write_json(
                status_path,
                {
                    "running": True,
                    "task_dir": str(task_dir),
                    "completed": summary["completed"],
                    "count_requested": args.count,
                    "anomaly_count": summary["anomaly_count"],
                    "last_index": index,
                    "last_ok": item.get("ok"),
                    "last_errors": item.get("errors"),
                    "updated": summary["updated"],
                },
            )
            status = "PASS" if item.get("ok") else "FAIL"
            reasons = "; ".join(item.get("errors") or [])
            print_progress(
                f"LOOP {index:04d}/{args.count} {status} anomalies={summary['anomaly_count']}"
                + (f" reasons={reasons}" if reasons else "")
            )
    except Exception as exc:
        summary["stop_reason"] = str(exc)
        once.append_log(tool_log, log_lock, f"[{once.now_text()}] PLAYBACK LOOP TASK ERROR {exc}\n")
        print_progress(f"PLAYBACK LOOP TASK ERROR {exc}")
        exit_code = 2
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
        anomalies = [entry for entry in summary["items"] if not entry.get("ok")]
        summary["completed"] = len(summary["items"])
        summary["passed"] = len([entry for entry in summary["items"] if entry.get("ok")])
        summary["anomaly_count"] = len(anomalies)
        summary["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        summary["updated"] = summary["finished"]
        write_json(summary_path, summary)
        write_json(anomalies_path, anomalies)
        append_err_record(err_path, anomalies)
        write_json(
            status_path,
            {
                "running": False,
                "task_dir": str(task_dir),
                "completed": summary["completed"],
                "count_requested": args.count,
                "anomaly_count": summary["anomaly_count"],
                "stop_reason": summary.get("stop_reason"),
                "updated": summary["updated"],
            },
        )

    print_progress(
        "FINISH "
        + json.dumps(
            {
                "task_dir": str(task_dir),
                "completed": summary.get("completed", 0),
                "anomalies": summary.get("anomaly_count", 0),
                "stop_reason": summary.get("stop_reason"),
            },
            ensure_ascii=False,
        )
    )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
