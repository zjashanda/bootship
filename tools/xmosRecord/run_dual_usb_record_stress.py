#!/usr/bin/env python3
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import serial


def load_stress_module():
    module_path = Path(__file__).resolve().with_name("run_usb_record_stress.py")
    spec = importlib.util.spec_from_file_location("usb_record_stress", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load module: {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


stress = load_stress_module()
loop = stress.loop
flow = stress.flow
once = stress.once


@dataclass
class DeviceConfig:
    key: str
    label: str
    csk_port: str
    csk_baud: int
    host_port: str
    host_baud: int
    power_prefix: str
    remote_record_root: str
    host_audio_path: str
    play_command: str
    tinycap_extra: str
    stop_command: str
    setup_commands: list[str]
    capture_mode: str
    record_seconds: float
    check_delay: float
    sample_rate: int
    channels: int
    bits: int
    expected_file_bytes: int
    task_remote_dir_name: str | None = None
    copy_record_root: str | None = None

    @property
    def power_off_command(self) -> str:
        return f"{self.power_prefix}.off"

    @property
    def power_on_command(self) -> str:
        return f"{self.power_prefix}.on"


@dataclass
class DeviceRuntime:
    config: DeviceConfig
    csk_log: Path
    host_log: Path
    tool_log: Path
    csk: Any
    host: Any
    bucket_dirs: dict[int, str]
    base_remote_dir_name: str


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def append_err_record(path: Path, iteration: int, device: str, remote_pcm: str, errors: list[str]) -> None:
    if not errors:
        return
    with path.open("a", encoding="utf-8", errors="replace") as file_obj:
        file_obj.write(f"iteration={iteration}\tdevice={device}\t{remote_pcm}\t" + "; ".join(errors) + "\n")


def make_bucket_dir(runtime: DeviceRuntime, records_per_dir: int, index: int) -> str:
    bucket_index = (index - 1) // records_per_dir
    if bucket_index not in runtime.bucket_dirs:
        if bucket_index == 0:
            name = runtime.config.task_remote_dir_name or runtime.base_remote_dir_name
        else:
            name = datetime.now().strftime("%Y%m%d%H%M%S")
        while name in runtime.bucket_dirs.values():
            time.sleep(1.0)
            name = datetime.now().strftime("%Y%m%d%H%M%S")
        runtime.bucket_dirs[bucket_index] = f"{runtime.config.remote_record_root.rstrip('/')}/{name}"
    return runtime.bucket_dirs[bucket_index]


def record_root_probe_path(remote_record_root: str) -> str:
    """For USB media paths, wait for the volume mount point before mkdir."""
    normalized = "/" + remote_record_root.strip("/")
    parts = normalized.strip("/").split("/")
    if len(parts) >= 3 and parts[0] == "mnt" and parts[1] == "media_rw":
        return f"/mnt/media_rw/{parts[2]}"
    return normalized


def wait_for_record_root_ready(
    host: Any,
    remote_record_root: str,
    timeout: float,
    tool_log: Path,
    lock: threading.Lock,
    tag: str,
) -> dict[str, Any]:
    if timeout <= 0:
        return {"ok": True, "skipped": True, "timeout": timeout}
    probe_path = record_root_probe_path(remote_record_root)
    marker = f"RECORD_ROOT_READY_{tag}"
    deadline = time.monotonic() + timeout
    attempt = 0
    last_text = ""
    while time.monotonic() < deadline:
        attempt += 1
        command = (
            f"if [ -d {probe_path} ]; then echo READY:{probe_path}; "
            f"else echo WAIT:{probe_path}; ls -ld /mnt/media_rw 2>/dev/null; fi; echo {marker}"
        )
        _, text, marker_ok = stress.host_marker(host, command, marker, timeout=3.0)
        last_text = text[-1200:]
        ready = f"READY:{probe_path}" in text
        once.append_log(
            tool_log,
            lock,
            (
                f"[{once.now_text()}] record root ready check attempt={attempt} "
                f"path={probe_path} ready={ready} marker_ok={marker_ok}\n"
            ),
        )
        if marker_ok and ready:
            return {
                "ok": True,
                "probe_path": probe_path,
                "attempts": attempt,
                "detail_tail": last_text,
            }
        time.sleep(2.0)
    return {
        "ok": False,
        "probe_path": probe_path,
        "attempts": attempt,
        "timeout": timeout,
        "detail_tail": last_text,
    }


def send_shared_power_commands(
    power_port: str,
    power_baud: int,
    runtimes: list[DeviceRuntime],
    power_log: Path,
    tool_log: Path,
    lock: threading.Lock,
    off_wait: float,
    read_seconds: float,
) -> tuple[dict[str, Any], dict[str, Any], float]:
    off_results: dict[str, Any] = {}
    on_results: dict[str, Any] = {}
    with serial.Serial(power_port, power_baud, timeout=0.1, write_timeout=1.0) as ser:
        ser.dtr = True
        ser.rts = True
        for runtime in runtimes:
            command = runtime.config.power_off_command
            once.append_log(tool_log, lock, f"[{once.now_text()}] {runtime.config.key} power off: {command}\n")
            off_results[runtime.config.key] = once.send_power_command(ser, command, power_log, lock, read_seconds)
        time.sleep(off_wait)
        on_time = time.monotonic()
        for runtime in runtimes:
            command = runtime.config.power_on_command
            once.append_log(tool_log, lock, f"[{once.now_text()}] {runtime.config.key} power on: {command}\n")
            on_results[runtime.config.key] = once.send_power_command(ser, command, power_log, lock, read_seconds)
    return off_results, on_results, on_time


def wait_all_devices_ready(
    runtimes: list[DeviceRuntime],
    on_time: float,
    tag: str,
    boot_timeout: float,
    tool_log: Path,
    lock: threading.Lock,
) -> dict[str, Any]:
    results: dict[str, Any] = {}
    threads: list[threading.Thread] = []

    def worker(runtime: DeviceRuntime) -> None:
        results[runtime.config.key] = once.wait_for_reboot_and_ready(
            csk=runtime.csk,
            host=runtime.host,
            on_time=on_time,
            tag=f"{tag}_{runtime.config.key}",
            timeout=boot_timeout,
            tool_log=tool_log,
            lock=lock,
        )

    for runtime in runtimes:
        thread = threading.Thread(target=worker, args=(runtime,), name=f"{runtime.config.key}-boot-wait", daemon=True)
        thread.start()
        threads.append(thread)
    for thread in threads:
        thread.join(timeout=boot_timeout + 5.0)
    for runtime in runtimes:
        results.setdefault(runtime.config.key, {"ok": False, "error": "boot wait thread did not finish"})
    return results


def shared_power_cycle_with_retries(
    runtimes: list[DeviceRuntime],
    args: argparse.Namespace,
    power_log: Path,
    tool_log: Path,
    lock: threading.Lock,
    tag: str,
) -> dict[str, Any]:
    attempts: list[dict[str, Any]] = []
    for attempt in range(1, args.max_power_retries + 1):
        once.append_log(
            tool_log,
            lock,
            f"[{once.now_text()}] shared power-cycle attempt {attempt}/{args.max_power_retries}: off + on\n",
        )
        try:
            off_results, on_results, on_time = send_shared_power_commands(
                power_port=args.power_port,
                power_baud=args.power_baud,
                runtimes=runtimes,
                power_log=power_log,
                tool_log=tool_log,
                lock=lock,
                off_wait=args.off_wait,
                read_seconds=args.power_read_seconds,
            )
        except Exception as exc:
            off_results = {runtime.config.key: {"ok": False, "error": str(exc)} for runtime in runtimes}
            on_results = {runtime.config.key: {"ok": False, "error": str(exc)} for runtime in runtimes}
            on_time = time.monotonic()
            once.append_log(tool_log, lock, f"[{once.now_text()}] shared power port failed: {exc}\n")

        reboot_results = wait_all_devices_ready(
            runtimes=runtimes,
            on_time=on_time,
            tag=f"{tag}_{attempt}",
            boot_timeout=args.boot_timeout,
            tool_log=tool_log,
            lock=lock,
        )
        ok = all(
            bool(off_results.get(runtime.config.key, {}).get("ok"))
            and bool(on_results.get(runtime.config.key, {}).get("ok"))
            and bool(reboot_results.get(runtime.config.key, {}).get("ok"))
            for runtime in runtimes
        )
        attempt_result = {
            "attempt": attempt,
            "off": off_results,
            "on": on_results,
            "reboot": reboot_results,
            "ok": ok,
        }
        attempts.append(attempt_result)
        if ok:
            once.append_log(tool_log, lock, f"[{once.now_text()}] shared power-cycle attempt {attempt} succeeded\n")
            return {"ok": True, "attempts": attempts}
        once.append_log(tool_log, lock, f"[{once.now_text()}] shared power-cycle attempt {attempt} failed; retry\n")
    return {"ok": False, "attempts": attempts}


def enter_root_shell_loose(host: Any, tag: str) -> dict[str, Any]:
    marker = f"ROOT_READY_{tag}"
    since = time.monotonic()
    su_ok = host.write_line("su 0")
    time.sleep(0.8)
    marker_ok, text, marker_seen = flow.host_command_with_marker(host, f"id; echo {marker}", marker, timeout=5.0)
    combined = host.text_since(since) + text
    # Some boot consoles occasionally drop the leading "u" from uid=0.
    root_seen = any(token in combined for token in ("uid=0", "uid=0(root)", "id=0(root)", "gid=0(root)", "root@"))
    return {
        "ok": su_ok and marker_ok and marker_seen and root_seen,
        "su_write_ok": su_ok,
        "marker_write_ok": marker_ok,
        "marker_seen": marker_seen,
        "root_seen": root_seen,
        "detail_tail": combined[-1500:],
    }


def capture_play_then_cap(
    host: Any,
    tool_log: Path,
    lock: threading.Lock,
    remote_dir: str,
    remote_pcm: str,
    config: DeviceConfig,
    args: argparse.Namespace,
) -> dict[str, Any]:
    filename = remote_pcm.rstrip("/").rsplit("/", 1)[-1]
    dir_marker = "RECORD_DIR_" + datetime.now().strftime("%H%M%S")
    mkdir_command = f"mkdir -p {remote_dir}; cd {remote_dir}; pwd; echo {dir_marker}"
    mkdir_ok, mkdir_text, mkdir_marker_ok = stress.host_marker(host, mkdir_command, dir_marker, timeout=8.0)
    play = stress.retry_tinyplay(
        host=host,
        tool_log=tool_log,
        lock=lock,
        play_command=config.play_command,
        retry_count=args.play_retry_count,
        retry_interval=args.play_retry_interval,
    )
    if not play["ok"]:
        return {
            "mode": config.capture_mode,
            "mkdir_command": mkdir_command,
            "mkdir_write_ok": mkdir_ok,
            "mkdir_marker_ok": mkdir_marker_ok,
            "playback": play,
            "playing_seen": False,
            "capturing_seen": False,
            "captured_frames_seen": False,
            "detail_tail": (mkdir_text + play.get("detail_tail", ""))[-2500:],
        }

    tinycap_command = f"tinycap {filename} {config.tinycap_extra}"
    cap_since = time.monotonic()
    cap_ok = host.write_line(tinycap_command)
    cap_started = host.wait_for_text("Capturing sample:", timeout=args.capture_start_timeout, since=cap_since)
    elapsed = time.monotonic() - cap_since
    sleep_seconds = max(0.0, config.check_delay - elapsed)
    once.append_log(
        tool_log,
        lock,
        (
            f"[{once.now_text()}] {config.key} tinycap started={cap_started.ok}; "
            f"wait {sleep_seconds:.1f}s more ({config.check_delay:.1f}s after command) before check\n"
        ),
    )
    time.sleep(sleep_seconds)
    cap_text = host.text_since(cap_since)
    combined = mkdir_text + play.get("detail_tail", "") + cap_text
    return {
        "mode": config.capture_mode,
        "mkdir_command": mkdir_command,
        "mkdir_write_ok": mkdir_ok,
        "mkdir_marker_ok": mkdir_marker_ok,
        "playback": play,
        "playing_seen": play["playing_seen"],
        "tinycap_command": tinycap_command,
        "tinycap_write_ok": cap_ok,
        "capturing_seen": "Capturing sample:" in combined,
        "captured_frames_seen": "Captured" in cap_text,
        "detail_tail": combined[-3000:],
    }


def capture_cap_then_play(
    host: Any,
    tool_log: Path,
    lock: threading.Lock,
    remote_dir: str,
    remote_pcm: str,
    config: DeviceConfig,
    args: argparse.Namespace,
) -> dict[str, Any]:
    filename = remote_pcm.rstrip("/").rsplit("/", 1)[-1]
    dir_marker = "RECORD_DIR_" + datetime.now().strftime("%H%M%S")
    mkdir_command = f"mkdir -p {remote_dir}; cd {remote_dir}; pwd; echo {dir_marker}"
    mkdir_ok, mkdir_text, mkdir_marker_ok = stress.host_marker(host, mkdir_command, dir_marker, timeout=8.0)

    tinycap_command = f"tinycap {filename} {config.tinycap_extra} &"
    cap_since = time.monotonic()
    cap_ok = host.write_line(tinycap_command)
    cap_started = host.wait_for_text("Capturing sample:", timeout=args.capture_start_timeout, since=cap_since)

    play_since = time.monotonic()
    play_ok = host.write_line(config.play_command)
    play_started = host.wait_for_text("Playing sample:", timeout=args.play_retry_interval, since=play_since)

    elapsed = time.monotonic() - cap_since
    sleep_seconds = max(0.0, config.check_delay - elapsed)
    once.append_log(
        tool_log,
        lock,
        (
            f"[{once.now_text()}] {config.key} background tinycap started={cap_started.ok}; "
            f"tinyplay started={play_started.ok}; wait {sleep_seconds:.1f}s more before check\n"
        ),
    )
    time.sleep(sleep_seconds)
    text = host.text_since(cap_since)
    combined = mkdir_text + text
    return {
        "mode": config.capture_mode,
        "mkdir_command": mkdir_command,
        "mkdir_write_ok": mkdir_ok,
        "mkdir_marker_ok": mkdir_marker_ok,
        "play_command": config.play_command,
        "play_write_ok": play_ok,
        "tinycap_command": tinycap_command,
        "tinycap_write_ok": cap_ok,
        "playing_seen": "Playing sample:" in combined or play_started.ok,
        "capturing_seen": "Capturing sample:" in combined or cap_started.ok,
        "captured_frames_seen": "Captured" in combined,
        "detail_tail": combined[-3500:],
    }


def capture_device_sequence(
    host: Any,
    tool_log: Path,
    lock: threading.Lock,
    remote_dir: str,
    remote_pcm: str,
    config: DeviceConfig,
    args: argparse.Namespace,
) -> dict[str, Any]:
    if config.capture_mode == "cap_then_play":
        return capture_cap_then_play(host, tool_log, lock, remote_dir, remote_pcm, config, args)
    return capture_play_then_cap(host, tool_log, lock, remote_dir, remote_pcm, config, args)


def run_device_capture(
    runtime: DeviceRuntime,
    index: int,
    total: int,
    remote_dir: str,
    remote_pcm: str,
    args: argparse.Namespace,
    tag: str,
    lock: threading.Lock,
) -> dict[str, Any]:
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
    once.append_log(
        runtime.tool_log,
        lock,
        f"\n[{once.now_text()}] {config.key} iteration {index}/{total} capture remote_pcm={remote_pcm}\n",
    )
    try:
        serial_marker = f"{config.key.upper()}_SERIAL_READY_{tag}"
        _, serial_text, serial_ok = stress.host_marker(runtime.host, f"echo {serial_marker}", serial_marker, timeout=4.0)
        result["host_serial_ready"] = {"ok": serial_ok, "detail_tail": serial_text[-800:]}
        if not serial_ok:
            errors.append("host serial echo failed after boot")

        root_shell = enter_root_shell_loose(runtime.host, f"{config.key}_{tag}")
        result["root_shell"] = root_shell
        if not root_shell["ok"]:
            errors.append("failed to enter root shell")

        record_root_ready = wait_for_record_root_ready(
            host=runtime.host,
            remote_record_root=config.remote_record_root,
            timeout=args.record_root_ready_timeout,
            tool_log=runtime.tool_log,
            lock=lock,
            tag=f"{config.key}_{tag}",
        )
        result["record_root_ready"] = record_root_ready
        if not record_root_ready.get("ok"):
            errors.append(f"record root not ready: {config.remote_record_root}")

        if config.stop_command:
            service_marker = f"{config.key.upper()}_SERVICE_STOPPED_{tag}"
            _, service_text, service_ok = stress.host_marker(
                runtime.host,
                f"{config.stop_command}; echo {service_marker}",
                service_marker,
                timeout=8.0,
            )
            result["stop_service"] = {
                "command": config.stop_command,
                "marker_ok": service_ok,
                "detail_tail": service_text[-1000:],
            }
            if not service_ok:
                errors.append(f"{config.stop_command} marker not returned")
        time.sleep(args.after_stop_wait)

        setup_results = []
        for setup_index, setup_command in enumerate(config.setup_commands, start=1):
            setup_marker = f"{config.key.upper()}_SETUP_{setup_index}_{tag}"
            _, setup_text, setup_ok = stress.host_marker(
                runtime.host,
                f"{setup_command}; echo {setup_marker}",
                setup_marker,
                timeout=8.0,
            )
            setup_results.append(
                {
                    "command": setup_command,
                    "marker_ok": setup_ok,
                    "detail_tail": setup_text[-1000:],
                }
            )
            if not setup_ok:
                errors.append(f"setup command marker not returned: {setup_command}")
        if setup_results:
            result["setup_commands"] = setup_results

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
            sequence = capture_device_sequence(
                host=runtime.host,
                tool_log=runtime.tool_log,
                lock=lock,
                remote_dir=remote_dir,
                remote_pcm=remote_pcm,
                config=config,
                args=args,
            )
            result["sequence"] = sequence
            if not sequence.get("playing_seen"):
                errors.append(f"tinyplay failed after {args.play_retry_count} retries")
            if not sequence.get("capturing_seen"):
                errors.append("tinycap did not report Capturing sample")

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
                remote_check = sync_check["remote_check"]
                result["remote_check"] = remote_check
                if not sync_check.get("marker_ok"):
                    errors.append("sync marker not returned")
                size = remote_check.get("size_bytes")
                if size is None:
                    errors.append(f"could not parse post-sync remote file size for {remote_pcm}")
                elif not remote_check.get("expected_file_size_ok"):
                    errors.append(
                        f"post-sync remote file size {size} differs from fixed expected {config.expected_file_bytes} "
                        f"by {remote_check.get('expected_file_delta')} bytes"
                    )
    except Exception as exc:
        errors.append(str(exc))
        once.append_log(runtime.tool_log, lock, f"[{once.now_text()}] {config.key} capture ERROR {exc}\n")

    result["ok"] = not errors
    result["errors"] = list(dict.fromkeys(errors))
    result["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return result


def run_dual_iteration(
    index: int,
    args: argparse.Namespace,
    runtimes: list[DeviceRuntime],
    power_log: Path,
    tool_log: Path,
    lock: threading.Lock,
) -> dict[str, Any]:
    tag = datetime.now().strftime("%Y%m%d%H%M%S")
    remote_paths: dict[str, dict[str, str]] = {}
    for runtime in runtimes:
        remote_dir = make_bucket_dir(runtime, args.records_per_dir, index)
        remote_paths[runtime.config.key] = {
            "remote_dir": remote_dir,
            "remote_pcm": f"{remote_dir.rstrip('/')}/{tag}.pcm",
        }
    result: dict[str, Any] = {
        "iteration": index,
        "tag": tag,
        "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "remote_paths": remote_paths,
        "attempts": [],
    }

    for flow_attempt in range(1, args.max_same_record_restarts + 2):
        attempt: dict[str, Any] = {"flow_attempt": flow_attempt, "devices": {}}
        result["attempts"].append(attempt)
        once.append_log(
            tool_log,
            lock,
            f"\n[{once.now_text()}] ===== dual iteration {index}/{args.iterations} attempt {flow_attempt} =====\n",
        )
        if flow_attempt > 1:
            for runtime in runtimes:
                try:
                    stress.remove_remote_file(runtime.host, remote_paths[runtime.config.key]["remote_pcm"])
                except Exception as exc:
                    once.append_log(
                        runtime.tool_log,
                        lock,
                        f"[{once.now_text()}] remove old remote pcm failed: {exc}\n",
                    )

        power_result = shared_power_cycle_with_retries(
            runtimes=runtimes,
            args=args,
            power_log=power_log,
            tool_log=tool_log,
            lock=lock,
            tag=f"{tag}_{flow_attempt}",
        )
        attempt["power_cycle"] = power_result
        if not power_result["ok"]:
            attempt["errors"] = ["shared power cycle failed"]
            continue

        once.append_log(tool_log, lock, f"[{once.now_text()}] shared power ok; stable wait {args.stable_wait}s\n")
        time.sleep(args.stable_wait)

        device_results: dict[str, dict[str, Any]] = {}
        threads: list[threading.Thread] = []

        def worker(runtime: DeviceRuntime) -> None:
            paths = remote_paths[runtime.config.key]
            device_results[runtime.config.key] = run_device_capture(
                runtime=runtime,
                index=index,
                total=args.iterations,
                remote_dir=paths["remote_dir"],
                remote_pcm=paths["remote_pcm"],
                args=args,
                tag=f"{tag}_{flow_attempt}",
                lock=lock,
            )

        for runtime in runtimes:
            thread = threading.Thread(target=worker, args=(runtime,), name=f"{runtime.config.key}-capture", daemon=True)
            thread.start()
            threads.append(thread)
        for thread in threads:
            thread.join()
        for runtime in runtimes:
            device_results.setdefault(
                runtime.config.key,
                {
                    "device": runtime.config.key,
                    "label": runtime.config.label,
                    "ok": False,
                    "errors": ["capture thread did not return"],
                    **remote_paths[runtime.config.key],
                },
            )
        attempt["devices"] = device_results
        ok = all(item.get("ok") for item in device_results.values())
        attempt["ok"] = ok
        if ok:
            result["devices"] = device_results
            result["ok"] = True
            result["errors"] = []
            result["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            return result

        attempt["errors"] = [
            f"{device}: {'; '.join(item.get('errors', []))}"
            for device, item in device_results.items()
            if not item.get("ok")
        ]
        once.append_log(tool_log, lock, f"[{once.now_text()}] dual attempt failed: {attempt['errors']}\n")

    last_attempt = result["attempts"][-1] if result["attempts"] else {}
    result["devices"] = last_attempt.get("devices", {})
    result["ok"] = False
    result["errors"] = list(last_attempt.get("errors", ["dual iteration failed"]))
    result["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return result


def parse_available_kb(df_text: str) -> int | None:
    best: int | None = None
    for line in df_text.replace("\r", "\n").splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        if parts[1].isdigit() and parts[2].isdigit() and parts[3].isdigit():
            best = int(parts[3])
    return best


def check_free_space(
    runtime: DeviceRuntime,
    path: str,
    min_free_bytes: int,
    lock: threading.Lock,
) -> dict[str, Any]:
    marker = "DF_DONE_" + datetime.now().strftime("%H%M%S")
    _, text, marker_ok = stress.host_marker(runtime.host, f"df -k {path}; echo {marker}", marker, timeout=8.0)
    available_kb = parse_available_kb(text)
    free_bytes = None if available_kb is None else available_kb * 1024
    free_unknown = free_bytes is None
    free_low = free_bytes is not None and free_bytes < min_free_bytes
    return {
        "device": runtime.config.key,
        "path": path,
        "marker_ok": marker_ok,
        "available_kb": available_kb,
        "free_bytes": free_bytes,
        "min_free_bytes": min_free_bytes,
        "free_ok": free_bytes is not None and free_bytes >= min_free_bytes,
        "free_low": free_low,
        "free_unknown": free_unknown,
        "detail_tail": text[-1500:],
    }


def copy_bucket_to_usb(
    runtime: DeviceRuntime,
    source_dir: str,
    expected_count: int,
    args: argparse.Namespace,
    lock: threading.Lock,
) -> dict[str, Any]:
    config = runtime.config
    if not config.copy_record_root:
        return {"ok": True, "skipped": True, "source_dir": source_dir}
    bucket_name = source_dir.rstrip("/").rsplit("/", 1)[-1]
    target_dir = f"{config.copy_record_root.rstrip('/')}/{bucket_name}"
    copy_root_ready = wait_for_record_root_ready(
        host=runtime.host,
        remote_record_root=config.copy_record_root,
        timeout=args.copy_root_ready_timeout,
        tool_log=runtime.tool_log,
        lock=lock,
        tag=f"{config.key}_copy_{bucket_name}",
    )
    if not copy_root_ready.get("ok"):
        return {
            "ok": False,
            "source_dir": source_dir,
            "target_dir": target_dir,
            "expected_count": expected_count,
            "copied_count": 0,
            "copy_root_ready": copy_root_ready,
            "error": f"copy root not ready: {config.copy_record_root}",
        }
    marker = f"COPY_DONE_{config.key}_{datetime.now().strftime('%H%M%S')}"
    command = (
        f"mkdir -p {target_dir} && "
        f"cp -f {source_dir.rstrip('/')}/*.pcm {target_dir}/ && "
        f"sync && echo COPY_LIST_{config.key} && "
        f"for f in {target_dir}/*.pcm; do [ -f $f ] && wc -c $f; done && "
        f"echo COPY_COUNT_{config.key} && "
        f"ls {target_dir}/*.pcm 2>/dev/null | wc -l && "
        f"echo {marker}"
    )
    once.append_log(
        runtime.tool_log,
        lock,
        f"[{once.now_text()}] {config.key} copy bucket source={source_dir} target={target_dir}\n",
    )
    write_ok, text, marker_ok = stress.host_marker(runtime.host, command, marker, timeout=args.copy_timeout)
    sizes: dict[str, int] = {}
    for line in text.replace("\r", "\n").splitlines():
        match = re.search(r"(\d+)\s+(/[^ \t\r\n]+\.pcm)\s*$", line.strip())
        if match:
            sizes[match.group(2)] = int(match.group(1))
    wrong_sizes = {path: size for path, size in sizes.items() if int(size) != int(config.expected_file_bytes)}
    copied_count = len(sizes)
    ok = bool(write_ok) and bool(marker_ok) and copied_count == expected_count and not wrong_sizes
    result = {
        "ok": ok,
        "source_dir": source_dir,
        "target_dir": target_dir,
        "copy_root_ready": copy_root_ready,
        "expected_count": expected_count,
        "copied_count": copied_count,
        "expected_file_bytes": config.expected_file_bytes,
        "wrong_sizes": wrong_sizes,
        "write_ok": write_ok,
        "marker_ok": marker_ok,
        "command": command,
        "detail_tail": text[-4000:],
    }
    once.append_log(
        runtime.tool_log,
        lock,
        (
            f"[{once.now_text()}] {config.key} copy bucket done ok={ok} "
            f"copied_count={copied_count} expected_count={expected_count} target={target_dir}\n"
        ),
    )
    return result


def copy_all_record_root_to_usb(
    runtime: DeviceRuntime,
    source_root: str,
    expected_min_count: int,
    args: argparse.Namespace,
    lock: threading.Lock,
) -> dict[str, Any]:
    config = runtime.config
    if not config.copy_record_root:
        return {"ok": True, "skipped": True, "source_root": source_root}
    normalized_source = source_root.rstrip("/")
    target_root = config.copy_record_root.rstrip("/")
    copy_root_ready = wait_for_record_root_ready(
        host=runtime.host,
        remote_record_root=target_root,
        timeout=args.copy_root_ready_timeout,
        tool_log=runtime.tool_log,
        lock=lock,
        tag=f"{config.key}_copy_all",
    )
    if not copy_root_ready.get("ok"):
        return {
            "ok": False,
            "source_root": normalized_source,
            "target_root": target_root,
            "expected_min_count": expected_min_count,
            "source_count": 0,
            "target_matched_count": 0,
            "copy_root_ready": copy_root_ready,
            "error": f"copy root not ready: {target_root}",
        }

    marker = f"COPY_ALL_DONE_{config.key}_{datetime.now().strftime('%H%M%S')}"
    command = (
        f"SRC={normalized_source}; DST={target_root}; "
        f"mkdir -p $DST && "
        "find $SRC -type f -name '*.pcm' | while read f; do "
        'rel=${f#$SRC/}; dir=${rel%/*}; '
        'if [ "$dir" = "$rel" ]; then mkdir -p "$DST"; else mkdir -p "$DST/$dir"; fi; '
        'cp -f "$f" "$DST/$rel"; '
        "done; "
        f"sync && echo COPY_ALL_SOURCE_{config.key} && "
        "find $SRC -type f -name '*.pcm' -exec wc -c {} \\; && "
        f"echo COPY_ALL_TARGET_{config.key} && "
        "find $DST -type f -name '*.pcm' -exec wc -c {} \\; && "
        f"echo {marker}"
    )
    once.append_log(
        runtime.tool_log,
        lock,
        f"[{once.now_text()}] {config.key} copy all record root source={normalized_source} target={target_root}\n",
    )
    write_ok, text, marker_ok = stress.host_marker(runtime.host, command, marker, timeout=args.copy_timeout)
    source_sizes: dict[str, int] = {}
    target_sizes: dict[str, int] = {}
    source_prefix = f"{normalized_source}/"
    target_prefix = f"{target_root}/"
    for line in text.replace("\r", "\n").splitlines():
        match = re.search(r"(\d+)\s+(/[^ \t\r\n]+\.pcm)\s*$", line.strip())
        if not match:
            continue
        size = int(match.group(1))
        path = match.group(2)
        if path.startswith(source_prefix):
            source_sizes[path[len(source_prefix):]] = size
        elif path.startswith(target_prefix):
            target_sizes[path[len(target_prefix):]] = size

    missing = sorted(rel for rel in source_sizes if rel not in target_sizes)
    wrong_sizes = {
        rel: {"source": source_sizes[rel], "target": target_sizes.get(rel)}
        for rel in source_sizes
        if rel in target_sizes and int(source_sizes[rel]) != int(target_sizes[rel])
    }
    source_count = len(source_sizes)
    target_matched_count = sum(1 for rel in source_sizes if rel in target_sizes)
    ok = (
        bool(write_ok)
        and bool(marker_ok)
        and source_count >= expected_min_count
        and target_matched_count == source_count
        and not missing
        and not wrong_sizes
    )
    result = {
        "ok": ok,
        "source_root": normalized_source,
        "target_root": target_root,
        "copy_root_ready": copy_root_ready,
        "expected_min_count": expected_min_count,
        "source_count": source_count,
        "target_matched_count": target_matched_count,
        "missing_count": len(missing),
        "missing": missing[:50],
        "wrong_sizes": dict(list(wrong_sizes.items())[:50]),
        "wrong_sizes_count": len(wrong_sizes),
        "write_ok": write_ok,
        "marker_ok": marker_ok,
        "command": command,
        "detail_tail": text[-6000:],
    }
    once.append_log(
        runtime.tool_log,
        lock,
        (
            f"[{once.now_text()}] {config.key} copy all record root done ok={ok} "
            f"source_count={source_count} target_matched_count={target_matched_count} target={target_root}\n"
        ),
    )
    return result


def delete_source_bucket_after_copy(
    runtime: DeviceRuntime,
    source_dir: str,
    args: argparse.Namespace,
    lock: threading.Lock,
) -> dict[str, Any]:
    config = runtime.config
    source_root = config.remote_record_root.rstrip("/")
    copy_root = (config.copy_record_root or "").rstrip("/")
    normalized_source = source_dir.rstrip("/")
    if not normalized_source.startswith(f"{source_root}/"):
        return {
            "ok": False,
            "source_dir": source_dir,
            "error": f"refuse to delete source outside remote root: {source_root}",
        }
    if copy_root and (normalized_source == copy_root or normalized_source.startswith(f"{copy_root}/")):
        return {
            "ok": False,
            "source_dir": source_dir,
            "error": "refuse to delete source because it is inside copy root",
        }

    marker = f"DELETE_DONE_{config.key}_{datetime.now().strftime('%H%M%S')}"
    command = (
        f"rm -f {normalized_source}/*.pcm && "
        f"rmdir {normalized_source} 2>/dev/null || true; "
        f"sync && echo DELETE_COUNT_{config.key} && "
        f"ls {normalized_source}/*.pcm 2>/dev/null | wc -l && "
        f"echo {marker}"
    )
    once.append_log(
        runtime.tool_log,
        lock,
        f"[{once.now_text()}] {config.key} delete source bucket source={normalized_source}\n",
    )
    write_ok, text, marker_ok = stress.host_marker(
        runtime.host,
        command,
        marker,
        timeout=getattr(args, "delete_source_timeout", 300.0),
    )
    remaining_count: int | None = None
    lines = [line.strip() for line in text.replace("\r", "\n").splitlines() if line.strip()]
    for idx, line in enumerate(lines):
        if line == f"DELETE_COUNT_{config.key}" and idx + 1 < len(lines):
            try:
                remaining_count = int(lines[idx + 1])
            except ValueError:
                remaining_count = None
            break
    ok = bool(write_ok) and bool(marker_ok) and remaining_count == 0
    result = {
        "ok": ok,
        "source_dir": normalized_source,
        "remaining_pcm_count": remaining_count,
        "write_ok": write_ok,
        "marker_ok": marker_ok,
        "command": command,
        "detail_tail": text[-3000:],
    }
    once.append_log(
        runtime.tool_log,
        lock,
        (
            f"[{once.now_text()}] {config.key} delete source bucket done ok={ok} "
            f"remaining_pcm_count={remaining_count} source={normalized_source}\n"
        ),
    )
    return result


def delete_record_root_after_full_copy(
    runtime: DeviceRuntime,
    source_root: str,
    args: argparse.Namespace,
    lock: threading.Lock,
) -> dict[str, Any]:
    config = runtime.config
    normalized_source = source_root.rstrip("/")
    copy_root = (config.copy_record_root or "").rstrip("/")
    if normalized_source not in ("/data/record", config.remote_record_root.rstrip("/")):
        return {
            "ok": False,
            "source_root": normalized_source,
            "error": "refuse to delete unexpected record root",
        }
    if copy_root and (normalized_source == copy_root or normalized_source.startswith(f"{copy_root}/")):
        return {
            "ok": False,
            "source_root": normalized_source,
            "error": "refuse to delete source because it is inside copy root",
        }

    marker = f"DELETE_ALL_DONE_{config.key}_{datetime.now().strftime('%H%M%S')}"
    command = (
        f"SRC={normalized_source}; "
        "find $SRC -type f -name '*.pcm' | while read f; do rm -f \"$f\"; done; "
        "find $SRC -depth -type d | while read d; do "
        '[ "$d" = "$SRC" ] || rmdir "$d" 2>/dev/null || true; '
        "done; "
        f"sync && echo DELETE_ALL_COUNT_{config.key} && "
        "find $SRC -type f -name '*.pcm' | wc -l && "
        f"echo {marker}"
    )
    once.append_log(
        runtime.tool_log,
        lock,
        f"[{once.now_text()}] {config.key} delete all record root source={normalized_source}\n",
    )
    write_ok, text, marker_ok = stress.host_marker(
        runtime.host,
        command,
        marker,
        timeout=getattr(args, "delete_source_timeout", 300.0),
    )
    remaining_count: int | None = None
    lines = [line.strip() for line in text.replace("\r", "\n").splitlines() if line.strip()]
    for idx, line in enumerate(lines):
        if line == f"DELETE_ALL_COUNT_{config.key}" and idx + 1 < len(lines):
            try:
                remaining_count = int(lines[idx + 1])
            except ValueError:
                remaining_count = None
            break
    ok = bool(write_ok) and bool(marker_ok) and remaining_count == 0
    result = {
        "ok": ok,
        "source_root": normalized_source,
        "remaining_pcm_count": remaining_count,
        "write_ok": write_ok,
        "marker_ok": marker_ok,
        "command": command,
        "detail_tail": text[-3000:],
    }
    once.append_log(
        runtime.tool_log,
        lock,
        (
            f"[{once.now_text()}] {config.key} delete all record root done ok={ok} "
            f"remaining_pcm_count={remaining_count} source={normalized_source}\n"
        ),
    )
    return result


def build_device_configs(args: argparse.Namespace, base_remote_dir_name: str) -> list[DeviceConfig]:
    configs = [
        DeviceConfig(
            key="chaoge",
            label="朝歌",
            csk_port=args.chaoge_csk_port,
            csk_baud=args.chaoge_csk_baud,
            host_port=args.chaoge_host_port,
            host_baud=args.chaoge_host_baud,
            power_prefix=args.chaoge_power_prefix,
            remote_record_root=args.chaoge_remote_record_root or args.remote_record_root,
            host_audio_path=args.chaoge_host_audio_path,
            play_command=args.chaoge_play_command,
            tinycap_extra=args.chaoge_tinycap_extra,
            stop_command=args.chaoge_stop_command,
            setup_commands=[command for command in args.chaoge_setup_command if command],
            capture_mode=args.chaoge_capture_mode,
            record_seconds=args.chaoge_record_seconds,
            check_delay=args.chaoge_check_delay,
            sample_rate=args.chaoge_sample_rate,
            channels=args.channels,
            bits=args.bits,
            expected_file_bytes=args.chaoge_expected_file_bytes,
            task_remote_dir_name=args.chaoge_remote_dir_name or base_remote_dir_name,
            copy_record_root=args.chaoge_copy_record_root,
        ),
        DeviceConfig(
            key="chuangwei",
            label="创维",
            csk_port=args.chuangwei_csk_port,
            csk_baud=args.chuangwei_csk_baud,
            host_port=args.chuangwei_host_port,
            host_baud=args.chuangwei_host_baud,
            power_prefix=args.chuangwei_power_prefix,
            remote_record_root=args.chuangwei_remote_record_root or args.remote_record_root,
            host_audio_path=args.chuangwei_host_audio_path,
            play_command=args.chuangwei_play_command,
            tinycap_extra=args.chuangwei_tinycap_extra,
            stop_command=args.chuangwei_stop_command,
            setup_commands=[command for command in args.chuangwei_setup_command if command],
            capture_mode=args.chuangwei_capture_mode,
            record_seconds=args.chuangwei_record_seconds,
            check_delay=args.chuangwei_check_delay,
            sample_rate=args.chuangwei_sample_rate,
            channels=args.channels,
            bits=args.bits,
            expected_file_bytes=args.chuangwei_expected_file_bytes,
            task_remote_dir_name=args.chuangwei_remote_dir_name or base_remote_dir_name,
            copy_record_root=args.chuangwei_copy_record_root,
        ),
    ]
    if args.devices == "chaoge":
        return [configs[0]]
    if args.devices == "chuangwei":
        return [configs[1]]
    return configs


def main() -> int:
    parser = argparse.ArgumentParser(description="Dual-device USB record stress with one shared power serial.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--task-name", default=None)
    parser.add_argument("--devices", choices=("both", "chaoge", "chuangwei"), default="both")
    parser.add_argument("--iterations", type=int, default=5)
    parser.add_argument("--power-port", default="COM5")
    parser.add_argument("--power-baud", type=int, default=115200)
    parser.add_argument("--max-power-retries", type=int, default=3)
    parser.add_argument("--max-same-record-restarts", type=int, default=3)
    parser.add_argument("--off-wait", type=float, default=2.0)
    parser.add_argument("--power-read-seconds", type=float, default=2.0)
    parser.add_argument("--boot-timeout", type=float, default=90.0)
    parser.add_argument("--stable-wait", type=float, default=10.0)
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
    parser.add_argument("--min-start-seconds", type=float, default=0.0)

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
    args = parser.parse_args()

    try:
        stop_at = stress.parse_stop_at(args.stop_at)
    except ValueError as exc:
        parser.error(str(exc))

    root = Path(args.root).resolve()
    base_remote_dir_name = datetime.now().strftime("%Y%m%d%H%M%S")
    task_name = args.task_name or f"task_{datetime.now().strftime('%Y%m%d_%H%M%S')}_dual_usb_record_stress"
    task_dir = root / "record" / task_name
    task_dir.mkdir(parents=True, exist_ok=True)
    tool_log = task_dir / "tool.log"
    power_log = task_dir / f"{once.safe_log_component(args.power_port)}_shared_power.log"
    summary_path = task_dir / "summary.json"
    err_path = task_dir / "errRecord.txt"
    log_lock = threading.Lock()

    tool_log.write_text(
        "bootship dual-device USB record stress task\n"
        f"started={once.now_text()}\n"
        f"iterations={args.iterations}\n",
        encoding="utf-8",
    )
    power_log.write_text(f"Shared power serial log\nport={args.power_port}@{args.power_baud}\nstarted={once.now_text()}\n", encoding="utf-8")
    if err_path.exists():
        err_path.unlink()

    configs = build_device_configs(args, base_remote_dir_name)
    runtimes: list[DeviceRuntime] = []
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
            DeviceRuntime(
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
        "iterations_requested": args.iterations,
        "stop_at": stop_at.strftime("%Y-%m-%d %H:%M:%S") if stop_at else None,
        "min_start_seconds": args.min_start_seconds,
        "remote_record_root": args.remote_record_root,
        "records_per_dir": args.records_per_dir,
        "disk_check_interval": args.disk_check_interval,
        "min_free_bytes": args.min_free_bytes,
        "power": {
            "port": f"{args.power_port}@{args.power_baud}",
            "log": str(power_log),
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
        "iterations": [],
        "disk_checks": [],
        "stopped_by_time": False,
        "stopped_by_disk": False,
        "stop_reason": None,
    }
    write_json(summary_path, summary)

    fatal_errors: list[str] = []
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
        time.sleep(2.0)

        for index in range(1, args.iterations + 1):
            if stop_at is not None:
                remaining = (stop_at - datetime.now()).total_seconds()
                if remaining <= 0:
                    summary["stopped_by_time"] = True
                    summary["stop_reason"] = f"stop_at reached before iteration {index}"
                    print(summary["stop_reason"], flush=True)
                    break
                if remaining < args.min_start_seconds:
                    summary["stopped_by_time"] = True
                    summary["stop_reason"] = (
                        f"remaining {remaining:.1f}s is less than min_start_seconds "
                        f"{args.min_start_seconds:.1f}s before iteration {index}"
                    )
                    print(summary["stop_reason"], flush=True)
                    break

            print(f"双设备第 {index}/{args.iterations} 次开始", flush=True)
            iteration = run_dual_iteration(index, args, runtimes, power_log, tool_log, log_lock)
            summary["iterations"].append(iteration)

            for device_key, item in iteration.get("devices", {}).items():
                append_err_record(err_path, index, device_key, item.get("remote_pcm", ""), item.get("errors", []))

            if args.disk_check_interval > 0 and index % args.disk_check_interval == 0:
                checks = [
                    check_free_space(runtime, runtime.config.remote_record_root, args.min_free_bytes, log_lock)
                    for runtime in runtimes
                ]
                summary["disk_checks"].append({"iteration": index, "checks": checks})
                bad = [check for check in checks if check.get("free_low")]
                if bad:
                    summary["stopped_by_disk"] = True
                    summary["stop_reason"] = f"disk free below threshold after iteration {index}"
                    print(summary["stop_reason"], flush=True)

            ok_count = sum(1 for item in summary["iterations"] if item.get("ok"))
            summary["ok_count"] = ok_count
            summary["fail_count"] = len(summary["iterations"]) - ok_count
            summary["remote_bucket_dirs"] = {runtime.config.key: runtime.bucket_dirs for runtime in runtimes}
            summary["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            completed_all = len(summary["iterations"]) == args.iterations
            stopped_ok = summary["stopped_by_time"] or summary["stopped_by_disk"]
            summary["ok"] = summary["fail_count"] == 0 and (completed_all or stopped_ok)
            write_json(summary_path, summary)

            device_print = {}
            for device_key, item in iteration.get("devices", {}).items():
                size = item.get("remote_check", {}).get("size_bytes")
                expected = item.get("expected_file_bytes")
                device_print[device_key] = {
                    "ok": item.get("ok"),
                    "file": item.get("remote_pcm"),
                    "size": size,
                    "expected": expected,
                    "delta": None if size is None or expected is None else int(size) - int(expected),
                    "errors": item.get("errors", []),
                }
            print(
                f"双设备第 {index}/{args.iterations} 次结束 {'PASS' if iteration.get('ok') else 'FAIL'} "
                + json.dumps(device_print, ensure_ascii=False),
                flush=True,
            )
            if summary["stopped_by_disk"]:
                break
            if index < args.iterations:
                time.sleep(2.0)
    except Exception as exc:
        fatal_errors.append(str(exc))
        once.append_log(tool_log, log_lock, f"[{once.now_text()}] FATAL {exc}\n")
    finally:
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

    if fatal_errors:
        summary["fatal_errors"] = fatal_errors
        append_err_record(err_path, 0, "(fatal)", "", fatal_errors)
    ok_count = sum(1 for item in summary["iterations"] if item.get("ok"))
    summary["ok_count"] = ok_count
    summary["fail_count"] = len(summary["iterations"]) - ok_count
    summary["remote_bucket_dirs"] = {runtime.config.key: runtime.bucket_dirs for runtime in runtimes}
    completed_all = len(summary["iterations"]) == args.iterations
    stopped_ok = summary.get("stopped_by_time") or summary.get("stopped_by_disk")
    summary["ok"] = not fatal_errors and summary["fail_count"] == 0 and (completed_all or stopped_ok)
    summary["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    write_json(summary_path, summary)
    print(
        json.dumps(
            {
                "task_dir": str(task_dir),
                "ok": summary["ok"],
                "ok_count": summary["ok_count"],
                "fail_count": summary["fail_count"],
                "fatal_errors": fatal_errors,
                "remote_bucket_dirs": summary.get("remote_bucket_dirs"),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
