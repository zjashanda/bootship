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


def dedupe(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value and value not in result:
            result.append(value)
    return result


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def append_err_record(err_path: Path, anomalies: list[dict[str, Any]]) -> None:
    if not anomalies:
        if err_path.exists():
            err_path.unlink()
        return
    lines: list[str] = []
    for item in anomalies:
        pcm = item.get("recording", {}).get("pcm") or item.get("pcm") or item.get("iteration_dir", "")
        reasons = "; ".join(item.get("errors") or item.get("reasons") or ["unknown abnormal"])
        lines.append(f"{item.get('index')}\t{pcm}\t{reasons}")
    err_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def print_progress(message: str) -> None:
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)


def is_record_failure(item: dict[str, Any], expected_bytes: int | None) -> tuple[bool, str | None]:
    if item.get("power_cycle") and not item["power_cycle"].get("ok"):
        return True, "power cycle failed before recording"
    if item.get("host_audio_file") and not item["host_audio_file"].get("ok"):
        return True, "host audio file was not ready before recording"
    if item.get("audio_device_restart") and not item["audio_device_restart"].get("ok"):
        return True, "audio device restart failed before recording"

    attempts = item.get("recorder_start_attempts")
    if attempts is not None and not any(attempt.get("started") for attempt in attempts):
        return True, "recorder failed to start"

    if item.get("recorder_timed_out"):
        return True, "recorder timed out"
    if item.get("recorder_exit_code") not in (None, 0):
        return True, f"recorder exit code {item.get('recorder_exit_code')}"

    recording = item.get("recording")
    if recording is None:
        return True, "recording was not created"
    if not recording.get("exists"):
        return True, "recording file missing"
    if expected_bytes is not None and recording.get("size_bytes") != expected_bytes:
        return True, f"recording size {recording.get('size_bytes')} != {expected_bytes}"
    return False, None


def run_iteration(
    index: int,
    args: argparse.Namespace,
    root: Path,
    task_dir: Path,
    tool_log: Path,
    power_log: Path,
    csk: Any,
    host: Any,
    log_lock: threading.Lock,
    analysis_module: Any,
    template_metrics: dict[str, Any],
) -> dict[str, Any]:
    started = datetime.now()
    timestamp = started.strftime("%Y%m%d_%H%M%S")
    pcm_path = task_dir / f"{index:04d}_{timestamp}.pcm"
    item: dict[str, Any] = {
        "index": index,
        "started": started.strftime("%Y-%m-%d %H:%M:%S"),
        "timestamp": timestamp,
        "recording": {"pcm": str(pcm_path), "exists": False, "size_bytes": -1},
    }
    errors: list[str] = []

    once.append_log(tool_log, log_lock, f"\n===== loop {index:04d}/{args.count} started {once.now_text()} =====\n")
    proc = None
    try:
        tag = f"{timestamp}_{index:04d}"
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
        item["power_cycle"] = power_result
        if not power_result["ok"]:
            errors.append("power cycle failed after full off+on retries")
            raise RuntimeError(errors[-1])

        once.append_log(
            tool_log,
            log_lock,
            (
                f"[{once.now_text()}] loop {index:04d}: device reboot confirmed on "
                f"{args.csk_port} and {args.host_port}; stable wait {args.stable_wait}s\n"
            ),
        )
        time.sleep(args.stable_wait)

        file_ready = once.wait_for_host_file(
            host=host,
            file_path=args.host_audio_path,
            tag=tag,
            timeout=args.host_file_timeout,
            tool_log=tool_log,
            lock=log_lock,
        )
        item["host_audio_file"] = file_ready
        if not file_ready["ok"]:
            errors.append(f"host audio file not ready: {args.host_audio_path}")
            raise RuntimeError(errors[-1])

        restart_mode = "never" if args.skip_audio_restart else args.audio_restart_mode
        if restart_mode == "always":
            audio_restart = once.restart_iflyrec_audio_device(tool_log, log_lock)
            item["audio_device_restart"] = audio_restart
            if not audio_restart["ok"]:
                errors.append("failed to restart iFlyRec USB Audio device before recording")
                raise RuntimeError(errors[-1])
        asio_ready = once.wait_for_asio_device(
            root=root,
            tool_log=tool_log,
            lock=log_lock,
            timeout=args.asio_ready_timeout,
        )
        item["asio_ready"] = asio_ready
        if not asio_ready["ok"] and restart_mode == "on-failure":
            audio_restart = once.restart_iflyrec_audio_device(tool_log, log_lock)
            item["audio_device_restart"] = audio_restart
            if audio_restart["ok"]:
                asio_ready = once.wait_for_asio_device(
                    root=root,
                    tool_log=tool_log,
                    lock=log_lock,
                    timeout=args.asio_ready_timeout,
                )
                item["asio_ready_after_restart"] = asio_ready
        if not asio_ready["ok"]:
            errors.append("ASIO device not ready before recording")
            raise RuntimeError(errors[-1])

        proc, recorder_attempts = once.start_recording_with_retries(
            root=root,
            pcm_path=pcm_path,
            tool_log=tool_log,
            lock=log_lock,
            duration=args.duration,
            retries=args.recorder_start_retries,
            retry_wait=args.recorder_retry_wait,
            settle_seconds=args.recorder_settle_seconds,
            recovery_on_failure=restart_mode in ("always", "on-failure"),
            recovery_wait_timeout=args.asio_recovery_timeout,
        )
        item["recorder_start_attempts"] = recorder_attempts
        if proc is None:
            errors.append("recorder failed to start after retries")
            raise RuntimeError(errors[-1])

        play_result = once.send_playback_with_root_fallback(
            host=host,
            command=args.command,
            timeout=args.playback_timeout,
            tool_log=tool_log,
            lock=log_lock,
        )
        item["playback"] = play_result
        if not play_result["ok"]:
            errors.append(f"{args.host_port} did not return Playing sample:")

        try:
            exit_code = proc.wait(timeout=args.duration + args.recorder_finish_slack)
            item["recorder_timed_out"] = False
        except Exception:
            proc.kill()
            exit_code = proc.wait(timeout=10)
            item["recorder_timed_out"] = True
            errors.append("recorder timed out and was killed")
        item["recorder_exit_code"] = exit_code
        if exit_code != 0:
            errors.append(f"recorder exit code {exit_code}")

        pcm_exists = pcm_path.exists()
        pcm_size = pcm_path.stat().st_size if pcm_exists else -1
        expected_bytes = once.EXPECTED_BYTES_60S if args.duration == 60 else None
        item["recording"] = {
            "pcm": str(pcm_path),
            "exists": pcm_exists,
            "size_bytes": pcm_size,
            "expected_bytes": expected_bytes,
        }
        if not pcm_exists:
            errors.append(f"recording missing: {pcm_path}")
        elif expected_bytes is not None and pcm_size != expected_bytes:
            errors.append(f"recording size {pcm_size} != {expected_bytes}")

        if pcm_exists:
            analysis = analysis_module.analyze_recording(pcm_path, template_metrics)
            item["analysis"] = {
                "ok": analysis.get("ok"),
                "reasons": analysis.get("reasons", []),
                "metrics": analysis_module.compact_metrics(analysis["metrics"]) if analysis.get("metrics") else None,
            }
            if not analysis.get("ok"):
                errors.extend(analysis.get("reasons", []))

        final_marker = f"FINAL_READY_{timestamp}_{index:04d}"
        final_since = time.monotonic()
        host.write_line(f"echo {final_marker}")
        final_ready = host.wait_for_text(final_marker, timeout=3.0, since=final_since)
        item["final_host_ready"] = {"ok": final_ready.ok, "detail": final_ready.detail}
        if not final_ready.ok:
            errors.append(f"final {args.host_port} echo failed; device may be unresponsive")
    except Exception as exc:
        errors.append(str(exc))
        once.append_log(tool_log, log_lock, f"[{once.now_text()}] loop {index:04d} ERROR {exc}\n")
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    item["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    item["errors"] = dedupe(errors)
    expected = once.EXPECTED_BYTES_60S if args.duration == 60 else None
    record_failed, record_failure_reason = is_record_failure(item, expected)
    item["record_failure"] = record_failed
    item["record_failure_reason"] = record_failure_reason
    item["ok"] = not item["errors"]

    if item["ok"]:
        once.append_log(tool_log, log_lock, f"[{once.now_text()}] loop {index:04d} PASSED\n")
    else:
        once.append_log(tool_log, log_lock, f"[{once.now_text()}] loop {index:04d} FAILED errors={item['errors']}\n")
    return item


def main() -> int:
    parser = argparse.ArgumentParser(description="Run repeated bootship power-cycle, playback, recording and analysis checks.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--template", default=None, help="Template PCM path. Defaults to record/20260424_153045.pcm.")
    parser.add_argument("--task-name", default=None)
    parser.add_argument("--count", type=int, default=1000)
    parser.add_argument("--duration", type=int, default=60)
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
    parser.add_argument("--recorder-start-retries", type=int, default=5)
    parser.add_argument("--recorder-retry-wait", type=float, default=5.0)
    parser.add_argument("--recorder-settle-seconds", type=float, default=3.0)
    parser.add_argument("--recorder-finish-slack", type=float, default=30.0)
    parser.add_argument("--asio-ready-timeout", type=float, default=60.0)
    parser.add_argument("--asio-recovery-timeout", type=float, default=30.0)
    parser.add_argument("--playback-timeout", type=float, default=8.0)
    parser.add_argument("--max-consecutive-record-failures", type=int, default=5)
    parser.add_argument(
        "--audio-restart-mode",
        choices=("on-failure", "always", "never"),
        default="on-failure",
        help="Restart iFlyRec before every recording, only after recorder startup failures, or never.",
    )
    parser.add_argument("--skip-audio-restart", action="store_true")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    record_dir = root / "record"
    record_dir.mkdir(parents=True, exist_ok=True)
    task_name = args.task_name or f"task_{datetime.now().strftime('%Y%m%d_%H%M%S')}_power_cycle_loop_{args.count}"
    task_dir = record_dir / task_name
    task_dir.mkdir(parents=True, exist_ok=True)

    tool_log = task_dir / "tool.log"
    csk_log = task_dir / f"{once.safe_log_component(args.csk_port)}_CSK算法日志.log"
    host_log = task_dir / f"{once.safe_log_component(args.host_port)}_上位机播音串口.log"
    power_log = task_dir / f"{once.safe_log_component(args.power_port)}_上下电控制串口.log"
    summary_path = task_dir / "summary.json"
    anomalies_path = task_dir / "anomalies.json"
    err_path = task_dir / "errRecord.txt"
    status_path = task_dir / "status.json"
    log_lock = threading.Lock()

    tool_log.write_text(
        "bootship power-cycle record loop task\n"
        f"started={once.now_text()}\n"
        f"task={task_name}\n"
        f"count={args.count}\n"
        f"duration={args.duration}\n"
        f"command={args.command}\n",
        encoding="utf-8",
    )
    csk_log.write_text(f"CSK algorithm log\nport={args.csk_port}@{args.csk_baud}\nstarted={once.now_text()}\n", encoding="utf-8")
    host_log.write_text(f"Host playback serial log\nport={args.host_port}@{args.host_baud}\nstarted={once.now_text()}\n", encoding="utf-8")
    power_log.write_text(f"Power control serial log\nport={args.power_port}@{args.power_baud}\nstarted={once.now_text()}\n", encoding="utf-8")

    ports = once.available_ports()
    required_ports = [args.csk_port.upper(), args.host_port.upper(), args.power_port.upper()]
    missing = [port for port in required_ports if port not in ports]

    analysis_module = once.load_analysis_module(root)
    template_path = Path(args.template) if args.template else root / "record" / "20260424_153045.pcm"
    if not template_path.is_absolute():
        template_path = root / template_path
    if not template_path.exists():
        raise SystemExit(f"template missing: {template_path}")
    template_metrics = analysis_module.compute_metrics(template_path)

    summary: dict[str, Any] = {
        "task_dir": str(task_dir),
        "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "count_requested": args.count,
        "duration": args.duration,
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
        "template": str(template_path),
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
            "record_failure_count": 0,
            "consecutive_record_failures": 0,
            "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        },
    )

    csk = once.ContinuousSerial(f"{args.csk_port}-CSK", args.csk_port, args.csk_baud, csk_log, log_lock)
    host = once.ContinuousSerial(f"{args.host_port}-HOST", args.host_port, args.host_baud, host_log, log_lock)
    consecutive_record_failures = 0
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
            item = run_iteration(
                index=index,
                args=args,
                root=root,
                task_dir=task_dir,
                tool_log=tool_log,
                power_log=power_log,
                csk=csk,
                host=host,
                log_lock=log_lock,
                analysis_module=analysis_module,
                template_metrics=template_metrics,
            )
            summary["items"].append(item)

            if item["record_failure"]:
                consecutive_record_failures += 1
            else:
                consecutive_record_failures = 0

            anomalies = [entry for entry in summary["items"] if not entry.get("ok")]
            summary["completed"] = len(summary["items"])
            summary["passed"] = len([entry for entry in summary["items"] if entry.get("ok")])
            summary["anomaly_count"] = len(anomalies)
            summary["record_failure_count"] = len([entry for entry in summary["items"] if entry.get("record_failure")])
            summary["consecutive_record_failures"] = consecutive_record_failures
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
                    "record_failure_count": summary["record_failure_count"],
                    "consecutive_record_failures": consecutive_record_failures,
                    "last_index": index,
                    "last_ok": item.get("ok"),
                    "last_errors": item.get("errors"),
                    "updated": summary["updated"],
                },
            )
            status = "PASS" if item.get("ok") else "FAIL"
            pcm = item.get("recording", {}).get("pcm", "")
            reasons = "; ".join(item.get("errors") or [])
            print_progress(
                f"LOOP {index:04d}/{args.count} {status} "
                f"anomalies={summary['anomaly_count']} "
                f"record_fail_streak={consecutive_record_failures} "
                f"pcm={pcm}"
                + (f" reasons={reasons}" if reasons else "")
            )

            if consecutive_record_failures >= args.max_consecutive_record_failures:
                summary["stop_reason"] = (
                    f"stopped after {consecutive_record_failures} consecutive recording failures"
                )
                once.append_log(tool_log, log_lock, f"[{once.now_text()}] {summary['stop_reason']}\n")
                print_progress(summary["stop_reason"])
                exit_code = 2
                break
    except Exception as exc:
        summary["stop_reason"] = str(exc)
        once.append_log(tool_log, log_lock, f"[{once.now_text()}] LOOP TASK ERROR {exc}\n")
        print_progress(f"LOOP TASK ERROR {exc}")
        exit_code = 2
    finally:
        summary["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S") if summary.get("stop_reason") else None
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
        summary["record_failure_count"] = len([entry for entry in summary["items"] if entry.get("record_failure")])
        summary["consecutive_record_failures"] = consecutive_record_failures
        summary["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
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
                "record_failure_count": summary["record_failure_count"],
                "consecutive_record_failures": consecutive_record_failures,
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
