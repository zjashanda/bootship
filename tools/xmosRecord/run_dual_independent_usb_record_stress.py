#!/usr/bin/env python3
from __future__ import annotations

import argparse
import importlib.util
import json
import queue
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import serial


def load_dual_module():
    module_path = Path(__file__).resolve().with_name("run_dual_usb_record_stress.py")
    spec = importlib.util.spec_from_file_location("dual_usb_record_stress", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load module: {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


dual = load_dual_module()
stress = dual.stress
loop = dual.loop
flow = dual.flow
once = dual.once


@dataclass
class PowerRequest:
    device_key: str
    label: str
    off_command: str
    on_command: str
    tag: str
    done: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] | None = None


class PowerQueue:
    def __init__(
        self,
        port: str,
        baud: int,
        power_log: Path,
        tool_log: Path,
        lock: threading.Lock,
        off_wait: float,
        read_seconds: float,
    ) -> None:
        self.port = port
        self.baud = baud
        self.power_log = power_log
        self.tool_log = tool_log
        self.lock = lock
        self.off_wait = off_wait
        self.read_seconds = read_seconds
        self.requests: queue.Queue[PowerRequest | None] = queue.Queue()
        self.thread = threading.Thread(target=self._run, name="shared-power-queue", daemon=True)
        self.stop_event = threading.Event()
        self.started = False

    def start(self) -> None:
        self.started = True
        self.thread.start()

    def stop(self) -> None:
        if not self.started:
            return
        self.stop_event.set()
        self.requests.put(None)
        self.thread.join(timeout=10.0)

    def submit(self, request: PowerRequest) -> PowerRequest:
        once.append_log(
            self.tool_log,
            self.lock,
            f"[{once.now_text()}] enqueue power request device={request.device_key} tag={request.tag}\n",
        )
        self.requests.put(request)
        return request

    def _run(self) -> None:
        while not self.stop_event.is_set():
            request = self.requests.get()
            if request is None:
                self.requests.task_done()
                break
            started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                once.append_log(
                    self.tool_log,
                    self.lock,
                    f"[{once.now_text()}] start queued power request device={request.device_key} tag={request.tag}\n",
                )
                with serial.Serial(self.port, self.baud, timeout=0.1, write_timeout=1.0) as ser:
                    ser.dtr = True
                    ser.rts = True
                    off_result = once.send_power_command(
                        ser,
                        request.off_command,
                        self.power_log,
                        self.lock,
                        self.read_seconds,
                    )
                    time.sleep(self.off_wait)
                    on_time = time.monotonic()
                    on_result = once.send_power_command(
                        ser,
                        request.on_command,
                        self.power_log,
                        self.lock,
                        self.read_seconds,
                    )
                ok = bool(off_result.get("ok")) and bool(on_result.get("ok"))
                request.result = {
                    "ok": ok,
                    "device": request.device_key,
                    "label": request.label,
                    "tag": request.tag,
                    "started": started,
                    "finished": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "off": off_result,
                    "on": on_result,
                    "on_time": on_time,
                }
            except Exception as exc:
                request.result = {
                    "ok": False,
                    "device": request.device_key,
                    "label": request.label,
                    "tag": request.tag,
                    "started": started,
                    "finished": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "error": str(exc),
                    "on_time": time.monotonic(),
                }
                once.append_log(
                    self.tool_log,
                    self.lock,
                    f"[{once.now_text()}] queued power request failed device={request.device_key}: {exc}\n",
                )
            finally:
                request.done.set()
                self.requests.task_done()


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def append_err_record(path: Path, device: str, iteration: int, remote_pcm: str, errors: list[str]) -> None:
    if not errors:
        return
    with path.open("a", encoding="utf-8", errors="replace") as file_obj:
        file_obj.write(f"device={device}\titeration={iteration}\t{remote_pcm}\t" + "; ".join(errors) + "\n")


def queued_power_cycle_with_retries(
    runtime: Any,
    power_queue: PowerQueue,
    args: argparse.Namespace,
    tool_log: Path,
    lock: threading.Lock,
    tag: str,
) -> dict[str, Any]:
    attempts: list[dict[str, Any]] = []
    for attempt in range(1, args.max_power_retries + 1):
        config = runtime.config
        request = PowerRequest(
            device_key=config.key,
            label=config.label,
            off_command=config.power_off_command,
            on_command=config.power_on_command,
            tag=f"{tag}_{attempt}",
        )
        power_queue.submit(request)
        request.done.wait()
        power_result = request.result or {
            "ok": False,
            "device": config.key,
            "tag": request.tag,
            "error": "power queue request returned no result",
            "on_time": time.monotonic(),
        }
        reboot_result = once.wait_for_reboot_and_ready(
            csk=runtime.csk,
            host=runtime.host,
            on_time=float(power_result.get("on_time", time.monotonic())),
            tag=f"{tag}_{attempt}_{config.key}",
            timeout=args.boot_timeout,
            tool_log=tool_log,
            lock=lock,
        )
        ok = bool(power_result.get("ok")) and bool(reboot_result.get("ok"))
        attempt_result = {
            "attempt": attempt,
            "power": power_result,
            "reboot": reboot_result,
            "ok": ok,
        }
        attempts.append(attempt_result)
        if ok:
            return {"ok": True, "attempts": attempts}
        once.append_log(
            tool_log,
            lock,
            f"[{once.now_text()}] {config.key} queued power-cycle attempt {attempt} failed; retry\n",
        )
    return {"ok": False, "attempts": attempts}


def should_stop_for_time(stop_at: datetime | None, min_start_seconds: float) -> tuple[bool, str | None]:
    if stop_at is None:
        return False, None
    remaining = (stop_at - datetime.now()).total_seconds()
    if remaining <= 0:
        return True, "stop_at reached"
    if remaining < min_start_seconds:
        return True, f"remaining {remaining:.1f}s is less than min_start_seconds {min_start_seconds:.1f}s"
    return False, None


def device_worker(
    runtime: Any,
    args: argparse.Namespace,
    power_queue: PowerQueue,
    summary: dict[str, Any],
    summary_path: Path,
    err_path: Path,
    stop_at: datetime | None,
    lock: threading.Lock,
) -> None:
    config = runtime.config
    device_summary = summary["device_runs"][config.key]
    try:
        for index in range(1, args.iterations + 1):
            stop, reason = should_stop_for_time(stop_at, args.min_start_seconds)
            if stop:
                device_summary["stopped_by_time"] = True
                device_summary["stop_reason"] = f"{reason} before {config.key} iteration {index}"
                print(device_summary["stop_reason"], flush=True)
                break

            tag = datetime.now().strftime("%Y%m%d%H%M%S")
            remote_dir = dual.make_bucket_dir(runtime, args.records_per_dir, index)
            remote_pcm = f"{remote_dir.rstrip('/')}/{tag}.pcm"
            print(f"{config.label} 第 {index}/{args.iterations} 次开始", flush=True)
            iteration: dict[str, Any] = {
                "device": config.key,
                "label": config.label,
                "iteration": index,
                "tag": tag,
                "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "remote_dir": remote_dir,
                "remote_pcm": remote_pcm,
                "attempts": [],
            }

            for flow_attempt in range(1, args.max_same_record_restarts + 2):
                attempt: dict[str, Any] = {"flow_attempt": flow_attempt}
                iteration["attempts"].append(attempt)
                if flow_attempt > 1:
                    try:
                        stress.remove_remote_file(runtime.host, remote_pcm)
                    except Exception as exc:
                        once.append_log(
                            runtime.tool_log,
                            lock,
                            f"[{once.now_text()}] {config.key} remove old remote pcm failed: {exc}\n",
                        )

                power_result = queued_power_cycle_with_retries(
                    runtime=runtime,
                    power_queue=power_queue,
                    args=args,
                    tool_log=runtime.tool_log,
                    lock=lock,
                    tag=f"{tag}_{flow_attempt}",
                )
                attempt["power_cycle"] = power_result
                if not power_result.get("ok"):
                    attempt["device_result"] = {
                        "ok": False,
                        "remote_pcm": remote_pcm,
                        "errors": ["queued power cycle failed"],
                    }
                    continue

                once.append_log(
                    runtime.tool_log,
                    lock,
                    f"[{once.now_text()}] {config.key} power-cycle ok; stable wait {args.stable_wait}s\n",
                )
                time.sleep(args.stable_wait)
                device_result = dual.run_device_capture(
                    runtime=runtime,
                    index=index,
                    total=args.iterations,
                    remote_dir=remote_dir,
                    remote_pcm=remote_pcm,
                    args=args,
                    tag=f"{tag}_{flow_attempt}",
                    lock=lock,
                )
                attempt["device_result"] = device_result
                if device_result.get("ok"):
                    iteration.update(device_result)
                    iteration["attempts"] = iteration["attempts"]
                    break
            else:
                last_result = iteration["attempts"][-1].get("device_result", {}) if iteration["attempts"] else {}
                iteration.update(last_result)
                iteration.setdefault("ok", False)
                iteration.setdefault("errors", ["iteration failed"])

            iteration.setdefault("ok", False)
            iteration.setdefault("errors", [])
            iteration["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with lock:
                device_summary["iterations"].append(iteration)
                device_summary["ok_count"] = sum(1 for item in device_summary["iterations"] if item.get("ok"))
                device_summary["fail_count"] = len(device_summary["iterations"]) - device_summary["ok_count"]
                device_summary["remote_bucket_dirs"] = runtime.bucket_dirs
                device_summary["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                all_iterations = sum(len(item["iterations"]) for item in summary["device_runs"].values())
                all_ok = sum(item.get("ok_count", 0) for item in summary["device_runs"].values())
                summary["iterations_total"] = all_iterations
                summary["ok_count_total"] = all_ok
                summary["fail_count_total"] = all_iterations - all_ok
                write_json(summary_path, summary)
            append_err_record(err_path, config.key, index, remote_pcm, iteration.get("errors", []))

            size = iteration.get("remote_check", {}).get("size_bytes")
            expected = iteration.get("expected_file_bytes")
            delta = None if size is None or expected is None else int(size) - int(expected)
            status = "PASS" if iteration.get("ok") else "FAIL"
            print(
                f"{config.label} 第 {index}/{args.iterations} 次结束 {status} "
                f"file={iteration.get('remote_pcm')} size={size} expected={expected} "
                f"delta={delta} errors={iteration.get('errors', [])}",
                flush=True,
            )

            if args.disk_check_interval > 0 and index % args.disk_check_interval == 0:
                disk_check = dual.check_free_space(runtime, config.remote_record_root, args.min_free_bytes, lock)
                with lock:
                    device_summary["disk_checks"].append({"iteration": index, "check": disk_check})
                    write_json(summary_path, summary)
                if disk_check.get("free_low"):
                    device_summary["stopped_by_disk"] = True
                    device_summary["stop_reason"] = f"disk free below threshold after {config.key} iteration {index}"
                    print(device_summary["stop_reason"], flush=True)
                    break
                if disk_check.get("free_unknown"):
                    once.append_log(
                        runtime.tool_log,
                        lock,
                        (
                            f"[{once.now_text()}] {config.key} disk free unknown after iteration {index}; "
                            "continue because only confirmed free space below threshold should stop the task\n"
                        ),
                    )

            if config.copy_record_root and index % args.records_per_dir == 0:
                first_full_copy = (
                    args.copy_all_record_root_on_first_copy
                    and not device_summary.get("full_record_root_copy_done")
                )
                if first_full_copy:
                    copy_result = dual.copy_all_record_root_to_usb(
                        runtime=runtime,
                        source_root=config.remote_record_root,
                        expected_min_count=args.records_per_dir,
                        args=args,
                        lock=lock,
                    )
                    with lock:
                        device_summary.setdefault("full_copy_checks", []).append(
                            {"iteration": index, "source_root": config.remote_record_root, "copy": copy_result}
                        )
                        if copy_result.get("ok"):
                            device_summary["full_record_root_copy_done"] = True
                        write_json(summary_path, summary)
                    copy_status = "PASS" if copy_result.get("ok") else "FAIL"
                    print(
                        f"{config.label} 第 {index}/{args.iterations} 次后首次复制全部录音 {copy_status} "
                        f"source={config.remote_record_root} target={copy_result.get('target_root')} "
                        f"source_count={copy_result.get('source_count')} matched={copy_result.get('target_matched_count')} "
                        f"missing={copy_result.get('missing_count')} wrong_sizes={copy_result.get('wrong_sizes_count')}",
                        flush=True,
                    )
                    if not copy_result.get("ok"):
                        append_err_record(
                            err_path,
                            config.key,
                            index,
                            config.remote_record_root,
                            [f"copy all record root failed: {copy_result.get('target_root')}"],
                        )
                    elif args.delete_source_after_copy:
                        delete_result = dual.delete_record_root_after_full_copy(
                            runtime=runtime,
                            source_root=config.remote_record_root,
                            args=args,
                            lock=lock,
                        )
                        with lock:
                            device_summary.setdefault("source_delete_all_checks", []).append(
                                {"iteration": index, "source_root": config.remote_record_root, "delete": delete_result}
                            )
                            write_json(summary_path, summary)
                        delete_status = "PASS" if delete_result.get("ok") else "FAIL"
                        print(
                            f"{config.label} 第 {index}/{args.iterations} 次后删除全部源录音 {delete_status} "
                            f"source={config.remote_record_root} remaining={delete_result.get('remaining_pcm_count')} "
                            f"error={delete_result.get('error')}",
                            flush=True,
                        )
                        if not delete_result.get("ok"):
                            append_err_record(
                                err_path,
                                config.key,
                                index,
                                config.remote_record_root,
                                [f"delete all record root failed: {delete_result.get('error') or config.remote_record_root}"],
                            )
                            if args.stop_on_source_delete_fail:
                                with lock:
                                    device_summary["stop_reason"] = (
                                        f"source root delete failed after {config.key} iteration {index}"
                                    )
                                    write_json(summary_path, summary)
                                break
                else:
                    copy_result = dual.copy_bucket_to_usb(
                        runtime=runtime,
                        source_dir=remote_dir,
                        expected_count=args.records_per_dir,
                        args=args,
                        lock=lock,
                    )
                    with lock:
                        device_summary.setdefault("copy_checks", []).append(
                            {"iteration": index, "source_dir": remote_dir, "copy": copy_result}
                        )
                        write_json(summary_path, summary)
                    copy_status = "PASS" if copy_result.get("ok") else "FAIL"
                    print(
                        f"{config.label} 第 {index}/{args.iterations} 次后复制分桶 {copy_status} "
                        f"source={remote_dir} target={copy_result.get('target_dir')} "
                        f"count={copy_result.get('copied_count')}/{copy_result.get('expected_count')} "
                        f"errors={copy_result.get('wrong_sizes')}",
                        flush=True,
                    )
                    if not copy_result.get("ok"):
                        append_err_record(
                            err_path,
                            config.key,
                            index,
                            remote_dir,
                            [f"copy bucket failed: {copy_result.get('target_dir')}"],
                        )
                    elif args.delete_source_after_copy:
                        delete_result = dual.delete_source_bucket_after_copy(
                            runtime=runtime,
                            source_dir=remote_dir,
                            args=args,
                            lock=lock,
                        )
                        with lock:
                            device_summary.setdefault("source_delete_checks", []).append(
                                {"iteration": index, "source_dir": remote_dir, "delete": delete_result}
                            )
                            write_json(summary_path, summary)
                        delete_status = "PASS" if delete_result.get("ok") else "FAIL"
                        print(
                            f"{config.label} 第 {index}/{args.iterations} 次后删除源分桶 {delete_status} "
                            f"source={remote_dir} remaining={delete_result.get('remaining_pcm_count')} "
                            f"error={delete_result.get('error')}",
                            flush=True,
                        )
                        if not delete_result.get("ok"):
                            append_err_record(
                                err_path,
                                config.key,
                                index,
                                remote_dir,
                                [f"delete source bucket failed: {delete_result.get('error') or remote_dir}"],
                            )
                            if args.stop_on_source_delete_fail:
                                with lock:
                                    device_summary["stop_reason"] = (
                                        f"source delete failed after {config.key} iteration {index}"
                                    )
                                    write_json(summary_path, summary)
                                break

            if index < args.iterations:
                time.sleep(args.between_iterations_wait)
    except Exception as exc:
        with lock:
            device_summary.setdefault("fatal_errors", []).append(str(exc))
            write_json(summary_path, summary)
        append_err_record(err_path, config.key, 0, "(fatal)", [str(exc)])
        once.append_log(runtime.tool_log, lock, f"[{once.now_text()}] {config.key} FATAL {exc}\n")
    finally:
        with lock:
            device_summary["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            write_json(summary_path, summary)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Independent dual-device USB record stress with queued shared power serial.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--task-name", default=None)
    parser.add_argument("--devices", choices=("both", "chaoge", "chuangwei"), default="both")
    parser.add_argument("--iterations", type=int, default=9999)
    parser.add_argument("--power-port", default="COM5")
    parser.add_argument("--power-baud", type=int, default=115200)
    parser.add_argument("--max-power-retries", type=int, default=3)
    parser.add_argument("--max-same-record-restarts", type=int, default=1)
    parser.add_argument("--off-wait", type=float, default=2.0)
    parser.add_argument("--power-read-seconds", type=float, default=2.0)
    parser.add_argument("--boot-timeout", type=float, default=90.0)
    parser.add_argument("--stable-wait", type=float, default=15.0)
    parser.add_argument("--between-iterations-wait", type=float, default=2.0)
    parser.add_argument("--remote-record-root", default="/data/record")
    parser.add_argument("--record-root-ready-timeout", type=float, default=0.0)
    parser.add_argument("--records-per-dir", type=int, default=100)
    parser.add_argument("--capture-start-timeout", type=float, default=15.0)
    parser.add_argument("--play-retry-count", type=int, default=10)
    parser.add_argument("--play-retry-interval", type=float, default=3.0)
    parser.add_argument("--host-file-timeout", type=float, default=120.0)
    parser.add_argument("--channels", type=int, default=8)
    parser.add_argument("--bits", type=int, default=16)
    parser.add_argument("--size-tolerance", type=float, default=0.08)
    parser.add_argument("--sync-timeout", type=float, default=180.0)
    parser.add_argument("--post-sync-wait", type=float, default=1.0)
    parser.add_argument("--after-stop-wait", type=float, default=3.0)
    parser.add_argument("--disk-check-interval", type=int, default=10)
    parser.add_argument("--min-free-bytes", type=int, default=1_073_741_824)
    parser.add_argument("--copy-timeout", type=float, default=3600.0)
    parser.add_argument("--copy-root-ready-timeout", type=float, default=120.0)
    parser.add_argument("--copy-all-record-root-on-first-copy", action="store_true")
    parser.add_argument("--delete-source-after-copy", action="store_true")
    parser.add_argument("--delete-source-timeout", type=float, default=300.0)
    parser.add_argument("--stop-on-source-delete-fail", action="store_true")
    parser.add_argument("--stop-at", default=None)
    parser.add_argument("--min-start-seconds", type=float, default=180.0)

    parser.add_argument("--chaoge-csk-port", default="COM13")
    parser.add_argument("--chaoge-csk-baud", type=int, default=921600)
    parser.add_argument("--chaoge-host-port", default="COM14")
    parser.add_argument("--chaoge-host-baud", type=int, default=115200)
    parser.add_argument("--chaoge-power-prefix", default="uut-switch4")
    parser.add_argument("--chaoge-remote-record-root", default=None)
    parser.add_argument("--chaoge-copy-record-root", default=None)
    parser.add_argument("--chaoge-host-audio-path", default="/data/sao40s.wav")
    parser.add_argument("--chaoge-play-command", default="tinyplay /data/sao40s.wav &")
    parser.add_argument("--chaoge-stop-command", default="stop iflytek_audio_middleware")
    parser.add_argument("--chaoge-setup-command", action="append", default=[])
    parser.add_argument("--chaoge-capture-mode", choices=("play_then_cap", "cap_then_play"), default="play_then_cap")
    parser.add_argument("--chaoge-sample-rate", type=int, default=16000)
    parser.add_argument("--chaoge-tinycap-extra", default="-d 0 -c 8 -r 16000 -b 16 -p 512 -T 50")
    parser.add_argument("--chaoge-record-seconds", type=float, default=50.0)
    parser.add_argument("--chaoge-check-delay", type=float, default=55.0)
    parser.add_argument("--chaoge-expected-file-bytes", type=int, default=12812332)
    parser.add_argument("--chaoge-remote-dir-name", default=None)

    parser.add_argument("--chuangwei-csk-port", default="COM9")
    parser.add_argument("--chuangwei-csk-baud", type=int, default=921600)
    parser.add_argument("--chuangwei-host-port", default="COM12")
    parser.add_argument("--chuangwei-host-baud", type=int, default=921600)
    parser.add_argument("--chuangwei-power-prefix", default="uut-switch3")
    parser.add_argument("--chuangwei-remote-record-root", default=None)
    parser.add_argument("--chuangwei-copy-record-root", default=None)
    parser.add_argument("--chuangwei-host-audio-path", default="/data/sao40s.wav")
    parser.add_argument("--chuangwei-play-command", default="tinyplay /data/sao40s.wav -D 0 -d 2 &")
    parser.add_argument("--chuangwei-stop-command", default="stop audioserver")
    parser.add_argument("--chuangwei-setup-command", action="append", default=["tinymix -D 0 0 110"])
    parser.add_argument("--chuangwei-capture-mode", choices=("play_then_cap", "cap_then_play"), default="cap_then_play")
    parser.add_argument("--chuangwei-sample-rate", type=int, default=48000)
    parser.add_argument("--chuangwei-tinycap-extra", default="-D 0 -d 2 -c 8 -r 48000 -b 16 -T 30")
    parser.add_argument("--chuangwei-record-seconds", type=float, default=30.0)
    parser.add_argument("--chuangwei-check-delay", type=float, default=35.0)
    parser.add_argument("--chuangwei-expected-file-bytes", type=int, default=23068716)
    parser.add_argument("--chuangwei-remote-dir-name", default=None)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        stop_at = stress.parse_stop_at(args.stop_at)
    except ValueError as exc:
        parser.error(str(exc))

    root = Path(args.root).resolve()
    base_remote_dir_name = datetime.now().strftime("%Y%m%d%H%M%S")
    task_name = args.task_name or f"task_{datetime.now().strftime('%Y%m%d_%H%M%S')}_dual_independent_usb_record_stress"
    task_dir = root / "record" / task_name
    task_dir.mkdir(parents=True, exist_ok=True)
    summary_path = task_dir / "summary.json"
    err_path = task_dir / "errRecord.txt"
    tool_log = task_dir / "tool.log"
    power_log = task_dir / f"{once.safe_log_component(args.power_port)}_queued_power.log"
    log_lock = threading.Lock()

    tool_log.write_text(
        "bootship independent dual-device USB record stress task\n"
        f"started={once.now_text()}\n",
        encoding="utf-8",
    )
    power_log.write_text(f"Queued power serial log\nport={args.power_port}@{args.power_baud}\nstarted={once.now_text()}\n", encoding="utf-8")
    if err_path.exists():
        err_path.unlink()

    configs = dual.build_device_configs(args, base_remote_dir_name)
    runtimes: list[Any] = []
    for config in configs:
        csk_log = task_dir / f"{config.key}_{once.safe_log_component(config.csk_port)}_csk.log"
        host_log = task_dir / f"{config.key}_{once.safe_log_component(config.host_port)}_host.log"
        device_tool_log = task_dir / f"{config.key}_tool.log"
        csk_log.write_text(
            f"{config.label} CSK log\nport={config.csk_port}@{config.csk_baud}\nstarted={once.now_text()}\n",
            encoding="utf-8",
        )
        host_log.write_text(
            f"{config.label} host log\nport={config.host_port}@{config.host_baud}\nstarted={once.now_text()}\n",
            encoding="utf-8",
        )
        device_tool_log.write_text(f"{config.label} tool log\nstarted={once.now_text()}\n", encoding="utf-8")
        runtimes.append(
            dual.DeviceRuntime(
                config=config,
                csk_log=csk_log,
                host_log=host_log,
                tool_log=device_tool_log,
                csk=once.ContinuousSerial(f"{config.key}-{config.csk_port}-CSK", config.csk_port, config.csk_baud, csk_log, log_lock),
                host=once.ContinuousSerial(f"{config.key}-{config.host_port}-HOST", config.host_port, config.host_baud, host_log, log_lock),
                bucket_dirs={},
                base_remote_dir_name=config.task_remote_dir_name or base_remote_dir_name,
            )
        )

    summary: dict[str, Any] = {
        "task_dir": str(task_dir),
        "mode": "independent_devices_queued_power",
        "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "iterations_requested_per_device": args.iterations,
        "stop_at": stop_at.strftime("%Y-%m-%d %H:%M:%S") if stop_at else None,
        "min_start_seconds": args.min_start_seconds,
        "remote_record_root": args.remote_record_root,
        "record_root_ready_timeout": args.record_root_ready_timeout,
        "records_per_dir": args.records_per_dir,
        "copy_all_record_root_on_first_copy": args.copy_all_record_root_on_first_copy,
        "delete_source_after_copy": args.delete_source_after_copy,
        "stop_on_source_delete_fail": args.stop_on_source_delete_fail,
        "disk_check_interval": args.disk_check_interval,
        "min_free_bytes": args.min_free_bytes,
        "power_queue": {
            "port": f"{args.power_port}@{args.power_baud}",
            "log": str(power_log),
            "policy": "serialize only power off/on commands; device capture loops run independently",
        },
        "devices": {
            runtime.config.key: {
                "label": runtime.config.label,
                "csk": f"{runtime.config.csk_port}@{runtime.config.csk_baud}",
                "host": f"{runtime.config.host_port}@{runtime.config.host_baud}",
                "power_off": runtime.config.power_off_command,
                "power_on": runtime.config.power_on_command,
                "sample_rate": runtime.config.sample_rate,
                "record_seconds": runtime.config.record_seconds,
                "check_delay": runtime.config.check_delay,
                "capture_mode": runtime.config.capture_mode,
                "remote_record_root": runtime.config.remote_record_root,
                "copy_record_root": runtime.config.copy_record_root,
                "stop_command": runtime.config.stop_command,
                "setup_commands": runtime.config.setup_commands,
                "play_command": runtime.config.play_command,
                "expected_file_bytes": runtime.config.expected_file_bytes,
                "tinycap_extra": runtime.config.tinycap_extra,
                "logs": {
                    "csk_log": str(runtime.csk_log),
                    "host_log": str(runtime.host_log),
                    "tool_log": str(runtime.tool_log),
                },
            }
            for runtime in runtimes
        },
        "device_runs": {
            runtime.config.key: {
                "label": runtime.config.label,
                "iterations": [],
                "disk_checks": [],
                "copy_checks": [],
                "full_copy_checks": [],
                "source_delete_checks": [],
                "source_delete_all_checks": [],
                "full_record_root_copy_done": False,
                "ok_count": 0,
                "fail_count": 0,
                "stopped_by_time": False,
                "stopped_by_disk": False,
                "stop_reason": None,
            }
            for runtime in runtimes
        },
        "iterations_total": 0,
        "ok_count_total": 0,
        "fail_count_total": 0,
    }
    write_json(summary_path, summary)

    fatal_errors: list[str] = []
    power_queue = PowerQueue(
        port=args.power_port,
        baud=args.power_baud,
        power_log=power_log,
        tool_log=tool_log,
        lock=log_lock,
        off_wait=args.off_wait,
        read_seconds=args.power_read_seconds,
    )
    threads: list[threading.Thread] = []
    try:
        ports = once.available_ports()
        required_ports = [args.power_port.upper()]
        for runtime in runtimes:
            required_ports.extend([runtime.config.csk_port.upper(), runtime.config.host_port.upper()])
        missing = sorted({port for port in required_ports if port not in ports})
        if missing:
            raise RuntimeError(f"missing serial ports: {missing}; available={sorted(ports)}")

        for runtime in runtimes:
            runtime.csk.start()
            runtime.host.start()
        power_queue.start()
        time.sleep(2.0)

        for runtime in runtimes:
            thread = threading.Thread(
                target=device_worker,
                args=(runtime, args, power_queue, summary, summary_path, err_path, stop_at, log_lock),
                name=f"{runtime.config.key}-independent-loop",
                daemon=True,
            )
            thread.start()
            threads.append(thread)
        for thread in threads:
            thread.join()
    except Exception as exc:
        fatal_errors.append(str(exc))
        once.append_log(tool_log, log_lock, f"[{once.now_text()}] FATAL {exc}\n")
        append_err_record(err_path, "(fatal)", 0, "", fatal_errors)
    finally:
        power_queue.stop()
        summary["serial_logger"] = {}
        for runtime in runtimes:
            summary["serial_logger"][runtime.config.key] = {
                "csk_port": runtime.config.csk_port,
                "csk_errors": runtime.csk.errors,
                "csk_open_count": runtime.csk.open_count,
                "csk_disconnect_count": runtime.csk.disconnect_count,
                "host_port": runtime.config.host_port,
                "host_errors": runtime.host.errors,
                "host_open_count": runtime.host.open_count,
                "host_disconnect_count": runtime.host.disconnect_count,
            }
            runtime.csk.stop()
            runtime.host.stop()

    summary["fatal_errors"] = fatal_errors
    summary["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    summary["remote_bucket_dirs"] = {runtime.config.key: runtime.bucket_dirs for runtime in runtimes}
    all_iterations = sum(len(item["iterations"]) for item in summary["device_runs"].values())
    all_ok = sum(item.get("ok_count", 0) for item in summary["device_runs"].values())
    summary["iterations_total"] = all_iterations
    summary["ok_count_total"] = all_ok
    summary["fail_count_total"] = all_iterations - all_ok
    summary["ok"] = not fatal_errors and summary["fail_count_total"] == 0
    write_json(summary_path, summary)
    print(
        json.dumps(
            {
                "task_dir": str(task_dir),
                "ok": summary["ok"],
                "iterations_total": summary["iterations_total"],
                "ok_count_total": summary["ok_count_total"],
                "fail_count_total": summary["fail_count_total"],
                "device_counts": {
                    key: {
                        "ok_count": value.get("ok_count"),
                        "fail_count": value.get("fail_count"),
                        "iterations": len(value.get("iterations", [])),
                        "stop_reason": value.get("stop_reason"),
                    }
                    for key, value in summary["device_runs"].items()
                },
                "fatal_errors": fatal_errors,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
