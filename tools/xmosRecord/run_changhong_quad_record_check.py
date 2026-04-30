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


def load_dual_module() -> Any:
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
flow = dual.flow
once = dual.once


def shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


@dataclass
class PowerRequest:
    device_key: str
    label: str
    off_command: str
    on_command: str
    fallback_off_command: str | None = None
    fallback_on_command: str | None = None
    tag: str = ""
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
        self.thread = threading.Thread(target=self._run, name="changhong-power-queue", daemon=True)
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

    def _send_with_fallback(self, ser: serial.Serial, command: str, fallback: str | None) -> dict[str, Any]:
        first = once.send_power_command(ser, command, self.power_log, self.lock, self.read_seconds)
        if first.get("ok") or not fallback or fallback == command:
            return {"ok": bool(first.get("ok")), "primary": first, "used": command}
        once.append_log(
            self.tool_log,
            self.lock,
            f"[{once.now_text()}] power command failed, try fallback: {command} -> {fallback}\n",
        )
        second = once.send_power_command(ser, fallback, self.power_log, self.lock, self.read_seconds)
        return {
            "ok": bool(second.get("ok")),
            "primary": first,
            "fallback": second,
            "used": fallback if second.get("ok") else command,
        }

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
                    off_result = self._send_with_fallback(ser, request.off_command, request.fallback_off_command)
                    time.sleep(self.off_wait)
                    on_time = time.monotonic()
                    on_result = self._send_with_fallback(ser, request.on_command, request.fallback_on_command)
                request.result = {
                    "ok": bool(off_result.get("ok")) and bool(on_result.get("ok")),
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


def exact_line_seen(text: str, token: str) -> bool:
    for line in text.replace("\r", "\n").splitlines():
        cleaned = line.replace("\b", "").strip()
        if cleaned == token:
            return True
    return False


def mount_point_for_path(path: str) -> str | None:
    normalized = path.rstrip("/")
    if normalized == "/mnt/media_rw/sda1" or normalized.startswith("/mnt/media_rw/sda1/"):
        return "/mnt/media_rw/sda1"
    return None


def wait_for_record_mount(runtime: Any, remote_record_root: str, args: argparse.Namespace, tag: str) -> dict[str, Any]:
    mount_point = mount_point_for_path(remote_record_root)
    if mount_point is None:
        return {"ok": True, "skipped": True, "reason": f"no mount wait rule for {remote_record_root}"}
    deadline = time.monotonic() + args.record_mount_timeout
    attempts: list[dict[str, Any]] = []
    attempt = 0
    while time.monotonic() < deadline:
        attempt += 1
        marker = f"{runtime.config.key.upper()}_MOUNT_DONE_{tag}_{attempt}"
        ok_token = f"{runtime.config.key.upper()}_MOUNT_OK_{tag}_{attempt}"
        missing_token = f"{runtime.config.key.upper()}_MOUNT_MISSING_{tag}_{attempt}"
        command = (
            f"cat /proc/mounts | awk '{{print $2}}' | grep -Fxq {shell_quote(mount_point)} "
            f"&& echo {ok_token} || echo {missing_token}; echo {marker}"
        )
        _, text, marker_ok = stress.host_marker(runtime.host, command, marker, timeout=8.0)
        ok = exact_line_seen(text, ok_token)
        attempts.append(
            {
                "attempt": attempt,
                "marker_ok": marker_ok,
                "ok": ok,
                "detail_tail": text[-1000:],
            }
        )
        if ok:
            return {"ok": True, "mount_point": mount_point, "attempts": attempts}
        time.sleep(args.record_mount_retry_interval)
    return {"ok": False, "mount_point": mount_point, "attempts": attempts}


def append_err_record(path: Path, device: str, iteration: int, remote_pcm: str, errors: list[str]) -> None:
    if not errors:
        return
    with path.open("a", encoding="utf-8", errors="replace") as file_obj:
        file_obj.write(f"device={device}\titeration={iteration}\t{remote_pcm}\t" + "; ".join(errors) + "\n")


def wait_for_host_ready(runtime: Any, on_time: float, tag: str, timeout: float, tool_log: Path, lock: threading.Lock) -> dict[str, Any]:
    marker = f"BOOT_READY_{tag}"
    deadline = time.monotonic() + timeout
    attempt = 0
    last: dict[str, Any] = {"ok": False, "marker": marker, "attempts": 0}
    while time.monotonic() < deadline:
        attempt += 1
        since = time.monotonic()
        runtime.host.write_line(f"echo {marker}")
        host_ready = runtime.host.wait_for_text(marker, timeout=2.0, since=since)
        csk_marker = runtime.csk.has_reboot_marker(on_time)
        host_marker = runtime.host.has_reboot_marker(on_time, min_bytes=20)
        last = {
            "ok": host_ready.ok,
            "marker": marker,
            "attempts": attempt,
            "host_ready": host_ready.detail,
            "csk_marker": csk_marker.detail,
            "host_marker": host_marker.detail,
        }
        once.append_log(
            tool_log,
            lock,
            (
                f"[{once.now_text()}] {runtime.config.key} boot check attempt={attempt} "
                f"host_ready={host_ready.ok} details=({host_ready.detail}; {csk_marker.detail}; {host_marker.detail})\n"
            ),
        )
        if host_ready.ok:
            return last
        time.sleep(2.0)
    return last


def queued_power_cycle(
    runtime: Any,
    power_queue: PowerQueue,
    args: argparse.Namespace,
    lock: threading.Lock,
    tag: str,
) -> dict[str, Any]:
    attempts: list[dict[str, Any]] = []
    config = runtime.config
    for attempt in range(1, args.max_power_retries + 1):
        off_command = config.power_off_command
        on_command = config.power_on_command
        request = PowerRequest(
            device_key=config.key,
            label=config.label,
            off_command=off_command,
            on_command=on_command,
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
        reboot = wait_for_host_ready(
            runtime=runtime,
            on_time=float(power_result.get("on_time", time.monotonic())),
            tag=f"{tag}_{attempt}_{config.key}",
            timeout=args.boot_timeout,
            tool_log=runtime.tool_log,
            lock=lock,
        )
        ok = bool(power_result.get("ok")) and bool(reboot.get("ok"))
        attempts.append({"attempt": attempt, "power": power_result, "reboot": reboot, "ok": ok})
        if ok:
            return {"ok": True, "attempts": attempts}
        once.append_log(runtime.tool_log, lock, f"[{once.now_text()}] {config.key} power-cycle attempt {attempt} failed\n")
    return {"ok": False, "attempts": attempts}


def capture_play_then_cap(runtime: Any, index: int, total: int, remote_dir: str, remote_pcm: str, args: argparse.Namespace, tag: str, lock: threading.Lock) -> dict[str, Any]:
    config = runtime.config
    expected_bytes = int(config.sample_rate * config.channels * (config.bits // 8) * config.record_seconds)
    result: dict[str, Any] = {
        "device": config.key,
        "label": config.label,
        "iteration": index,
        "remote_dir": remote_dir,
        "remote_pcm": remote_pcm,
        "expected_bytes": expected_bytes,
        "expected_file_bytes": config.expected_file_bytes,
        "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    errors: list[str] = []
    stress.append_record_tag(runtime.csk_log, lock, index, total, remote_pcm)
    once.append_log(runtime.tool_log, lock, f"\n[{once.now_text()}] {config.key} iteration {index}/{total} capture remote_pcm={remote_pcm}\n")

    try:
        serial_marker = f"{config.key.upper()}_SERIAL_READY_{tag}"
        _, serial_text, serial_ok = stress.host_marker(runtime.host, f"echo {serial_marker}", serial_marker, timeout=4.0)
        result["host_serial_ready"] = {"ok": serial_ok, "detail_tail": serial_text[-800:]}
        if not serial_ok:
            errors.append("host serial echo failed after boot")

        root_shell = dual.enter_root_shell_loose(runtime.host, f"{config.key}_{tag}")
        result["root_shell"] = root_shell
        if not root_shell["ok"]:
            errors.append("failed to enter root shell")

        if not errors:
            mount_check = wait_for_record_mount(runtime, config.remote_record_root, args, tag)
            result["record_mount"] = mount_check
            if not mount_check.get("ok"):
                errors.append("/mnt/media_rw/sda1 is not mounted after wait; skip capture to avoid writing to a fake directory")

        if not errors and config.stop_command:
            service_marker = f"{config.key.upper()}_SERVICE_STOPPED_{tag}"
            _, service_text, service_ok = stress.host_marker(
                runtime.host,
                f"{config.stop_command}; echo {service_marker}",
                service_marker,
                timeout=8.0,
            )
            result["stop_service"] = {"command": config.stop_command, "marker_ok": service_ok, "detail_tail": service_text[-1000:]}
            if not service_ok:
                errors.append(f"{config.stop_command} marker not returned")
        time.sleep(args.after_stop_wait)

        if not errors:
            file_ready = flow.wait_for_remote_path(
                host=runtime.host,
                file_path=config.host_audio_path,
                tag=f"{config.key}_{tag}",
                timeout=args.host_file_timeout,
                tool_log=runtime.tool_log,
                lock=lock,
                use_root=False,
            )
            result["host_audio_file"] = file_ready
            if not file_ready["ok"]:
                errors.append(f"host audio file not ready: {config.host_audio_path}")

        if not errors:
            filename = remote_pcm.rstrip("/").rsplit("/", 1)[-1]
            dir_marker = f"{config.key.upper()}_RECORD_DIR_{tag}"
            mkdir_command = f"mkdir -p {shell_quote(remote_dir)} && cd {shell_quote(remote_dir)} && pwd && echo {dir_marker}"
            mkdir_ok, mkdir_text, mkdir_marker_ok = stress.host_marker(runtime.host, mkdir_command, dir_marker, timeout=8.0)
            play = stress.retry_tinyplay(
                host=runtime.host,
                tool_log=runtime.tool_log,
                lock=lock,
                play_command=config.play_command,
                retry_count=args.play_retry_count,
                retry_interval=args.play_retry_interval,
            )
            sequence: dict[str, Any] = {
                "mode": "play_then_cap",
                "mkdir_command": mkdir_command,
                "mkdir_write_ok": mkdir_ok,
                "mkdir_marker_ok": mkdir_marker_ok,
                "playback": play,
                "playing_seen": bool(play.get("playing_seen")),
                "capturing_seen": False,
                "captured_frames_seen": False,
                "detail_tail": (mkdir_text + play.get("detail_tail", ""))[-2500:],
            }
            if not mkdir_marker_ok:
                errors.append("record directory marker not returned")
            if not play.get("ok"):
                errors.append(f"tinyplay failed after {args.play_retry_count} retries")
            if not errors:
                tinycap_command = f"tinycap {shell_quote(filename)} {config.tinycap_extra}"
                cap_since = time.monotonic()
                cap_ok = runtime.host.write_line(tinycap_command)
                cap_started = runtime.host.wait_for_text("Capturing sample:", timeout=args.capture_start_timeout, since=cap_since)
                elapsed = time.monotonic() - cap_since
                sleep_seconds = max(0.0, config.check_delay - elapsed)
                once.append_log(
                    runtime.tool_log,
                    lock,
                    (
                        f"[{once.now_text()}] {config.key} tinycap started={cap_started.ok}; "
                        f"wait {sleep_seconds:.1f}s more ({config.check_delay:.1f}s after command) before check\n"
                    ),
                )
                time.sleep(sleep_seconds)
                cap_text = runtime.host.text_since(cap_since)
                combined = mkdir_text + play.get("detail_tail", "") + cap_text
                sequence.update(
                    {
                        "tinycap_command": tinycap_command,
                        "tinycap_write_ok": cap_ok,
                        "capturing_seen": "Capturing sample:" in combined,
                        "captured_frames_seen": "Captured" in cap_text,
                        "detail_tail": combined[-3000:],
                    }
                )
                if not sequence["capturing_seen"]:
                    errors.append("tinycap did not report Capturing sample")
            result["sequence"] = sequence

        if not errors:
            remote_check = stress.check_pcm(
                host=runtime.host,
                remote_pcm=remote_pcm,
                expected_bytes=expected_bytes,
                tolerance=args.size_tolerance,
                expected_file_bytes=config.expected_file_bytes,
            )
            result["remote_check"] = remote_check
            if not remote_check.get("marker_ok"):
                errors.append("remote file check marker not returned")
            size = remote_check.get("size_bytes")
            if size is None:
                errors.append(f"could not parse remote file size for {remote_pcm}")
            elif not remote_check.get("expected_file_size_ok"):
                errors.append(
                    f"remote file size {size} differs from fixed expected {config.expected_file_bytes} "
                    f"by {remote_check.get('expected_file_delta')} bytes"
                )

        if not errors:
            sync_check = stress.sync_and_recheck_pcm(
                host=runtime.host,
                remote_pcm=remote_pcm,
                expected_bytes=expected_bytes,
                tolerance=args.size_tolerance,
                expected_file_bytes=config.expected_file_bytes,
                sync_timeout=args.sync_timeout,
                post_sync_wait=args.post_sync_wait,
            )
            result["sync_and_recheck"] = sync_check
            result["remote_check"] = sync_check["remote_check"]
            if not sync_check.get("marker_ok"):
                errors.append("sync marker not returned")
            size = result["remote_check"].get("size_bytes")
            if size is None:
                errors.append(f"could not parse post-sync remote file size for {remote_pcm}")
            elif not result["remote_check"].get("expected_file_size_ok"):
                errors.append(
                    f"post-sync remote file size {size} differs from fixed expected {config.expected_file_bytes} "
                    f"by {result['remote_check'].get('expected_file_delta')} bytes"
                )
    except Exception as exc:
        errors.append(str(exc))
        once.append_log(runtime.tool_log, lock, f"[{once.now_text()}] {config.key} capture ERROR {exc}\n")

    result["ok"] = not errors
    result["errors"] = list(dict.fromkeys(errors))
    result["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return result


def make_configs(args: argparse.Namespace, remote_dir_name: str) -> list[Any]:
    device_rows = [
        ("changhong1", "Changhong1", "COM4", 921600, "COM5", 115200, "uut-switch1"),
        ("changhong2", "Changhong2", "COM9", 921600, "COM7", 115200, "uut-switch2"),
        ("changhong3", "Changhong3", "COM6", 921600, "COM3", 115200, "uut-switch3"),
        ("changhong4", "Changhong4", "COM10", 921600, "COM8", 115200, "uut-switch4"),
    ]
    selected = {item.strip().lower() for item in args.devices.split(",") if item.strip()}
    if selected != {"all"}:
        aliases = {
            "1": "changhong1",
            "2": "changhong2",
            "3": "changhong3",
            "4": "changhong4",
            "长虹1": "changhong1",
            "长虹2": "changhong2",
            "长虹3": "changhong3",
            "长虹4": "changhong4",
        }
        selected = {aliases.get(item, item) for item in selected}
        valid = {row[0] for row in device_rows}
        unknown = sorted(selected - valid)
        if unknown:
            raise ValueError(f"unknown devices in --devices: {unknown}; valid={sorted(valid)}")
        device_rows = [row for row in device_rows if row[0] in selected]
    return [
        dual.DeviceConfig(
            key=key,
            label=label,
            csk_port=csk_port,
            csk_baud=csk_baud,
            host_port=host_port,
            host_baud=host_baud,
            power_prefix=power_prefix,
            remote_record_root=args.remote_record_root,
            host_audio_path=args.host_audio_path,
            play_command=args.play_command,
            tinycap_extra=args.tinycap_extra,
            stop_command=args.stop_command,
            setup_commands=[],
            capture_mode="play_then_cap",
            record_seconds=args.record_seconds,
            check_delay=args.check_delay,
            sample_rate=args.sample_rate,
            channels=args.channels,
            bits=args.bits,
            expected_file_bytes=args.expected_file_bytes,
            task_remote_dir_name=remote_dir_name,
        )
        for key, label, csk_port, csk_baud, host_port, host_baud, power_prefix in device_rows
    ]


def device_worker(runtime: Any, args: argparse.Namespace, power_queue: PowerQueue, summary: dict[str, Any], summary_path: Path, err_path: Path, lock: threading.Lock) -> None:
    device_summary = summary["device_runs"][runtime.config.key]
    try:
        for index in range(1, args.iterations + 1):
            tag = datetime.now().strftime("%Y%m%d%H%M%S")
            remote_dir = dual.make_bucket_dir(runtime, args.records_per_dir, index)
            remote_pcm = f"{remote_dir.rstrip('/')}/{tag}.pcm"
            print(f"{runtime.config.label} 第 {index}/{args.iterations} 次开始", flush=True)
            iteration: dict[str, Any] = {
                "device": runtime.config.key,
                "label": runtime.config.label,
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
                        once.append_log(runtime.tool_log, lock, f"[{once.now_text()}] {runtime.config.key} remove old remote pcm failed: {exc}\n")
                power = queued_power_cycle(runtime, power_queue, args, lock, f"{tag}_{flow_attempt}")
                attempt["power_cycle"] = power
                if not power.get("ok"):
                    attempt["device_result"] = {"ok": False, "remote_pcm": remote_pcm, "errors": ["queued power cycle failed"]}
                    continue
                once.append_log(runtime.tool_log, lock, f"[{once.now_text()}] {runtime.config.key} power ok; stable wait {args.stable_wait}s\n")
                time.sleep(args.stable_wait)
                device_result = capture_play_then_cap(runtime, index, args.iterations, remote_dir, remote_pcm, args, f"{tag}_{flow_attempt}", lock)
                attempt["device_result"] = device_result
                if device_result.get("ok"):
                    iteration.update(device_result)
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
            append_err_record(err_path, runtime.config.key, index, remote_pcm, iteration.get("errors", []))
            size = iteration.get("remote_check", {}).get("size_bytes")
            expected = iteration.get("expected_file_bytes")
            delta = None if size is None or expected is None else int(size) - int(expected)
            status = "PASS" if iteration.get("ok") else "FAIL"
            print(
                f"{runtime.config.label} 第 {index}/{args.iterations} 次结束 {status} "
                f"file={iteration.get('remote_pcm')} size={size} expected={expected} "
                f"delta={delta} errors={iteration.get('errors', [])}",
                flush=True,
            )
            if index < args.iterations:
                time.sleep(args.between_iterations_wait)
    except Exception as exc:
        with lock:
            device_summary.setdefault("fatal_errors", []).append(str(exc))
            write_json(summary_path, summary)
        append_err_record(err_path, runtime.config.key, 0, "(fatal)", [str(exc)])
        once.append_log(runtime.tool_log, lock, f"[{once.now_text()}] {runtime.config.key} FATAL {exc}\n")
    finally:
        with lock:
            device_summary["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            write_json(summary_path, summary)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Changhong 4-device queued-power record check from yaceyunxing.txt.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--task-name", default=None)
    parser.add_argument("--devices", default="all", help="Comma-separated: all, changhong1,changhong3, or 1,3.")
    parser.add_argument("--iterations", type=int, default=5)
    parser.add_argument("--power-port", default="COM14")
    parser.add_argument("--power-baud", type=int, default=115200)
    parser.add_argument("--max-power-retries", type=int, default=2)
    parser.add_argument("--max-same-record-restarts", type=int, default=1)
    parser.add_argument("--off-wait", type=float, default=2.0)
    parser.add_argument("--power-read-seconds", type=float, default=2.0)
    parser.add_argument("--boot-timeout", type=float, default=90.0)
    parser.add_argument("--stable-wait", type=float, default=15.0)
    parser.add_argument("--between-iterations-wait", type=float, default=2.0)
    parser.add_argument("--remote-record-root", default="/mnt/media_rw/sda1/bsrecord")
    parser.add_argument("--records-per-dir", type=int, default=100)
    parser.add_argument("--record-mount-timeout", type=float, default=120.0)
    parser.add_argument("--record-mount-retry-interval", type=float, default=2.0)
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
    parser.add_argument("--host-audio-path", default="/data/sao40s.wav")
    parser.add_argument("--play-command", default="tinyplay /data/sao40s.wav &")
    parser.add_argument("--stop-command", default="stop iflytek_audio_middleware")
    parser.add_argument("--sample-rate", type=int, default=16000)
    parser.add_argument("--tinycap-extra", default="-d 0 -c 8 -r 16000 -b 16 -p 512 -T 50")
    parser.add_argument("--record-seconds", type=float, default=50.0)
    parser.add_argument("--check-delay", type=float, default=55.0)
    parser.add_argument("--expected-file-bytes", type=int, default=12812332)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    root = Path(args.root).resolve()
    remote_dir_name = datetime.now().strftime("%Y%m%d%H%M%S")
    task_name = args.task_name or f"task_{datetime.now().strftime('%Y%m%d_%H%M%S')}_changhong_quad_try5"
    task_dir = root / "record" / task_name
    task_dir.mkdir(parents=True, exist_ok=True)
    summary_path = task_dir / "summary.json"
    err_path = task_dir / "errRecord.txt"
    tool_log = task_dir / "tool.log"
    power_log = task_dir / f"{once.safe_log_component(args.power_port)}_queued_power.log"
    log_lock = threading.Lock()
    tool_log.write_text("changhong 4-device queued-power record check\n" f"started={once.now_text()}\n", encoding="utf-8")
    power_log.write_text(f"Queued power serial log\nport={args.power_port}@{args.power_baud}\nstarted={once.now_text()}\n", encoding="utf-8")
    if err_path.exists():
        err_path.unlink()

    configs = make_configs(args, remote_dir_name)
    runtimes: list[Any] = []
    for config in configs:
        csk_log = task_dir / f"{config.key}_{once.safe_log_component(config.csk_port)}_csk.log"
        host_log = task_dir / f"{config.key}_{once.safe_log_component(config.host_port)}_host.log"
        device_tool_log = task_dir / f"{config.key}_tool.log"
        csk_log.write_text(f"{config.label} CSK log\nport={config.csk_port}@{config.csk_baud}\nstarted={once.now_text()}\n", encoding="utf-8")
        host_log.write_text(f"{config.label} host log\nport={config.host_port}@{config.host_baud}\nstarted={once.now_text()}\n", encoding="utf-8")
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
                base_remote_dir_name=remote_dir_name,
            )
        )

    summary: dict[str, Any] = {
        "task_dir": str(task_dir),
        "source_file": str(root / "yaceyunxing.txt"),
        "mode": "changhong4_independent_devices_queued_power",
        "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "iterations_requested_per_device": args.iterations,
        "remote_record_root": args.remote_record_root,
        "records_per_dir": args.records_per_dir,
        "space_check": "disabled by request",
        "power_queue": {"port": f"{args.power_port}@{args.power_baud}", "log": str(power_log)},
        "devices": {
            runtime.config.key: {
                "label": runtime.config.label,
                "csk": f"{runtime.config.csk_port}@{runtime.config.csk_baud}",
                "host": f"{runtime.config.host_port}@{runtime.config.host_baud}",
                "power_off": runtime.config.power_off_command,
                "power_on": runtime.config.power_on_command,
                "power_fallback": "disabled; scheme uses uut-switch*.off/on directly",
                "sample_rate": runtime.config.sample_rate,
                "record_seconds": runtime.config.record_seconds,
                "stop_command": runtime.config.stop_command,
                "play_command": runtime.config.play_command,
                "tinycap_extra": runtime.config.tinycap_extra,
                "expected_file_bytes": runtime.config.expected_file_bytes,
                "remote_dir_name": remote_dir_name,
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
                "ok_count": 0,
                "fail_count": 0,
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
                args=(runtime, args, power_queue, summary, summary_path, err_path, log_lock),
                name=f"{runtime.config.key}-loop",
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
                    }
                    for key, value in summary["device_runs"].items()
                },
                "remote_bucket_dirs": summary["remote_bucket_dirs"],
                "fatal_errors": fatal_errors,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
