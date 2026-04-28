#!/usr/bin/env python3
from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import serial
from serial.tools import list_ports


DEFAULT_COMMAND = "tinyplay /data/sao.wav"
CSK_PORT = "COM46"
CSK_BAUD = 921600
HOST_PORT = "COM48"
HOST_BAUD = 115200
POWER_PORT = "COM49"
POWER_BAUD = 115200
EXPECTED_BYTES_60S = 46_080_000
REBOOT_KEYWORDS = (
    "boot",
    "uboot",
    "u-boot",
    "linux version",
    "starting kernel",
    "init:",
    "console:",
    "reboot",
    "reset",
    "csk",
)


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def append_log(path: Path, lock: threading.Lock, text: str) -> None:
    with lock:
        with path.open("a", encoding="utf-8", errors="replace") as file_obj:
            file_obj.write(text)
            file_obj.flush()


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def safe_log_component(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in value)


def available_ports() -> set[str]:
    return {port.device.upper() for port in list_ports.comports()}


@dataclass
class WaitResult:
    ok: bool
    detail: str


class ContinuousSerial:
    def __init__(
        self,
        name: str,
        port: str,
        baudrate: int,
        serial_log: Path,
        log_lock: threading.Lock,
    ) -> None:
        self.name = name
        self.port = port
        self.baudrate = baudrate
        self.serial_log = serial_log
        self.log_lock = log_lock
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.ser: serial.Serial | None = None
        self.io_lock = threading.Lock()
        self.data_lock = threading.Lock()
        self.chunks: list[tuple[float, str]] = []
        self.errors: list[str] = []
        self.open_count = 0
        self.disconnect_count = 0

    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, name=f"{self.name}-reader", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=5)
        with self.io_lock:
            if self.ser is not None:
                try:
                    self.ser.close()
                except Exception:
                    pass
                self.ser = None
        self._log_event("stopped")

    def _log_event(self, message: str) -> None:
        append_log(self.serial_log, self.log_lock, f"\n[{now_text()}][{self.name}] {message}\n")

    def _log_text(self, text: str) -> None:
        if not text:
            return
        with self.data_lock:
            self.chunks.append((time.monotonic(), text))
            if len(self.chunks) > 5000:
                self.chunks = self.chunks[-4000:]
        # Prefix every line so a shared serial.log stays readable.
        lines = text.replace("\r", "\n").splitlines()
        if not lines:
            return
        payload = "".join(f"[{now_text()}][{self.name}] {line}\n" for line in lines)
        append_log(self.serial_log, self.log_lock, payload)

    def _open(self) -> bool:
        try:
            self.ser = serial.Serial(
                self.port,
                self.baudrate,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=0.1,
                write_timeout=1.0,
            )
            self.ser.dtr = True
            self.ser.rts = True
            self.open_count += 1
            self._log_event(f"opened {self.port}@{self.baudrate}")
            return True
        except Exception as exc:
            message = f"open failed: {exc}"
            self.errors.append(message)
            self._log_event(message)
            self.ser = None
            return False

    def _run(self) -> None:
        while not self.stop_event.is_set():
            if self.ser is None or not self.ser.is_open:
                if not self._open():
                    time.sleep(1.0)
                    continue
            try:
                with self.io_lock:
                    waiting = self.ser.in_waiting if self.ser is not None else 0
                    data = self.ser.read(waiting or 1) if self.ser is not None else b""
                if data:
                    self._log_text(data.decode("utf-8", errors="replace"))
            except Exception as exc:
                self.disconnect_count += 1
                message = f"read failed/disconnected: {exc}"
                self.errors.append(message)
                self._log_event(message)
                with self.io_lock:
                    try:
                        if self.ser is not None:
                            self.ser.close()
                    except Exception:
                        pass
                    self.ser = None
                time.sleep(1.0)

    def write_line(self, line: str) -> bool:
        try:
            with self.io_lock:
                if self.ser is None or not self.ser.is_open:
                    raise RuntimeError("serial is not open")
                self.ser.write((line + "\r\n").encode("utf-8"))
                self.ser.flush()
            self._log_event(f">>> {line}")
            return True
        except Exception as exc:
            message = f"write failed for {line!r}: {exc}"
            self.errors.append(message)
            self._log_event(message)
            return False

    def text_since(self, since: float) -> str:
        with self.data_lock:
            return "".join(text for ts, text in self.chunks if ts >= since)

    def bytes_since(self, since: float) -> int:
        with self.data_lock:
            return sum(len(text.encode("utf-8", errors="replace")) for ts, text in self.chunks if ts >= since)

    def wait_for_text(self, needle: str, timeout: float, since: float | None = None) -> WaitResult:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            text = self.text_since(since or 0.0)
            if needle in text:
                return WaitResult(True, f"found {needle!r}")
            time.sleep(0.2)
        return WaitResult(False, f"timeout waiting for {needle!r}")

    def has_reboot_marker(self, since: float, min_bytes: int = 80) -> WaitResult:
        text = self.text_since(since)
        lowered = text.lower()
        found = [word for word in REBOOT_KEYWORDS if word in lowered]
        if found:
            return WaitResult(True, f"keywords={found[:5]}")
        byte_count = self.bytes_since(since)
        if byte_count >= min_bytes:
            return WaitResult(True, f"log activity after power-on bytes={byte_count}")
        return WaitResult(False, f"no reboot marker/log activity; bytes={byte_count}")


def send_power_command(ser: serial.Serial, command: str, serial_log: Path, lock: threading.Lock, read_seconds: float) -> dict[str, Any]:
    append_log(serial_log, lock, f"\n[{now_text()}] >>> {command}\n")
    result = {"command": command, "write_ok": False, "response": "", "error": None, "ok": False}
    try:
        ser.reset_input_buffer()
        ser.write((command + "\r\n").encode("utf-8"))
        ser.flush()
        result["write_ok"] = True
        deadline = time.monotonic() + read_seconds
        chunks: list[bytes] = []
        while time.monotonic() < deadline:
            waiting = ser.in_waiting
            if waiting:
                chunks.append(ser.read(waiting))
            time.sleep(0.05)
        response = b"".join(chunks).decode("utf-8", errors="replace")
        result["response"] = response
        if response:
            for line in response.replace("\r", "\n").splitlines():
                append_log(serial_log, lock, f"[{now_text()}] {line}\n")
        lowered = response.lower()
        result["ok"] = "error" not in lowered and "fail" not in lowered and "unknown" not in lowered
    except Exception as exc:
        result["error"] = str(exc)
        append_log(serial_log, lock, f"[{now_text()}] ERROR {exc}\n")
    return result


def wait_for_reboot_and_ready(
    csk: ContinuousSerial,
    host: ContinuousSerial,
    on_time: float,
    tag: str,
    timeout: float,
    tool_log: Path,
    lock: threading.Lock,
) -> dict[str, Any]:
    marker = f"BOOT_READY_{tag}"
    deadline = time.monotonic() + timeout
    host_ready = WaitResult(False, "not attempted")
    csk_marker = WaitResult(False, "not attempted")
    host_marker = WaitResult(False, "not attempted")
    attempt = 0
    while time.monotonic() < deadline:
        attempt += 1
        host.write_line(f"echo {marker}")
        host_ready = host.wait_for_text(marker, timeout=2.0, since=on_time)
        csk_marker = csk.has_reboot_marker(on_time)
        host_marker = host.has_reboot_marker(on_time, min_bytes=20)
        append_log(
            tool_log,
            lock,
            (
                f"[{now_text()}] reboot check attempt={attempt} "
                f"host_ready={host_ready.ok} csk_marker={csk_marker.ok} host_marker={host_marker.ok} "
                f"details=({host_ready.detail}; {csk_marker.detail}; {host_marker.detail})\n"
            ),
        )
        if host_ready.ok and csk_marker.ok and host_marker.ok:
            return {
                "ok": True,
                "marker": marker,
                "attempts": attempt,
                "host_ready": host_ready.detail,
                "csk_marker": csk_marker.detail,
                "host_marker": host_marker.detail,
            }
        time.sleep(2.0)
    return {
        "ok": False,
        "marker": marker,
        "attempts": attempt,
        "host_ready": host_ready.detail,
        "csk_marker": csk_marker.detail,
        "host_marker": host_marker.detail,
    }


def wait_for_host_file(
    host: ContinuousSerial,
    file_path: str,
    tag: str,
    timeout: float,
    tool_log: Path,
    lock: threading.Lock,
) -> dict[str, Any]:
    marker = f"FILE_READY_{tag}"
    deadline = time.monotonic() + timeout
    attempt = 0
    last_text = ""
    while time.monotonic() < deadline:
        attempt += 1
        since = time.monotonic()
        host.write_line(f"ls -l {file_path}; echo {marker}")
        marker_result = host.wait_for_text(marker, timeout=3.0, since=since)
        text = host.text_since(since)
        last_text = text[-1000:]
        exists = file_path in text and "No such file" not in text and "not found" not in text
        append_log(
            tool_log,
            lock,
            (
                f"[{now_text()}] host file check attempt={attempt} "
                f"marker={marker_result.ok} exists={exists} path={file_path}\n"
            ),
        )
        if marker_result.ok and exists:
            return {"ok": True, "attempts": attempt, "detail": f"{file_path} exists"}
        time.sleep(2.0)
    return {"ok": False, "attempts": attempt, "detail": f"{file_path} not ready", "last_text": last_text}


def power_cycle_with_retries(
    csk: ContinuousSerial,
    host: ContinuousSerial,
    power_port: str,
    power_baud: int,
    serial_log: Path,
    tool_log: Path,
    lock: threading.Lock,
    max_retries: int,
    off_wait: float,
    command_read_seconds: float,
    boot_timeout: float,
    tag: str,
) -> dict[str, Any]:
    attempts: list[dict[str, Any]] = []
    for attempt in range(1, max_retries + 1):
        append_log(tool_log, lock, f"[{now_text()}] power-cycle attempt {attempt}/{max_retries}: off + on\n")
        try:
            with serial.Serial(power_port, power_baud, timeout=0.1, write_timeout=1.0) as ser:
                ser.dtr = True
                ser.rts = True
                off_result = send_power_command(ser, "uut-switch4.off", serial_log, lock, command_read_seconds)
                time.sleep(off_wait)
                on_time = time.monotonic()
                on_result = send_power_command(ser, "uut-switch4.on", serial_log, lock, command_read_seconds)
        except Exception as exc:
            off_result = {"ok": False, "error": str(exc), "command": "uut-switch4.off"}
            on_result = {"ok": False, "error": str(exc), "command": "uut-switch4.on"}
            on_time = time.monotonic()
            append_log(tool_log, lock, f"[{now_text()}] COM49 open/power command failed: {exc}\n")

        reboot_result = wait_for_reboot_and_ready(
            csk=csk,
            host=host,
            on_time=on_time,
            tag=f"{tag}_{attempt}",
            timeout=boot_timeout,
            tool_log=tool_log,
            lock=lock,
        )
        ok = bool(off_result.get("ok")) and bool(on_result.get("ok")) and bool(reboot_result.get("ok"))
        attempt_result = {
            "attempt": attempt,
            "off": off_result,
            "on": on_result,
            "reboot": reboot_result,
            "ok": ok,
        }
        attempts.append(attempt_result)
        if ok:
            append_log(tool_log, lock, f"[{now_text()}] power-cycle attempt {attempt} succeeded\n")
            return {"ok": True, "attempts": attempts}
        append_log(
            tool_log,
            lock,
            (
                f"[{now_text()}] power-cycle attempt {attempt} failed; "
                "will retry full off+on group\n"
            ),
        )
    return {"ok": False, "attempts": attempts}


def load_analysis_module(root: Path):
    module_path = root / "tools" / "xmosRecord" / "run_xmos_record_task.py"
    spec = importlib.util.spec_from_file_location("xmos_record_task_analysis", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load analysis module: {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def start_recording(root: Path, pcm_path: Path, tool_log: Path, lock: threading.Lock, duration: int) -> subprocess.Popen:
    record_script = root / "tools" / "xmosRecord" / "record_asio_pcm.py"
    append_log(tool_log, lock, f"\n[{now_text()}] start recorder output={pcm_path}\n")
    log_handle = tool_log.open("a", encoding="utf-8", errors="replace")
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
                str(pcm_path),
            ],
            cwd=str(root),
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
    finally:
        log_handle.close()


def wait_for_asio_device(
    root: Path,
    tool_log: Path,
    lock: threading.Lock,
    timeout: float,
    interval: float = 2.0,
) -> dict[str, Any]:
    record_script = root / "tools" / "xmosRecord" / "record_asio_pcm.py"
    deadline = time.monotonic() + timeout
    attempts: list[dict[str, Any]] = []
    attempt = 0
    while True:
        attempt += 1
        try:
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", str(record_script), "--validate-only"],
                cwd=str(root),
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=20,
            )
            output = proc.stdout
            ok = proc.returncode == 0
            result = {"attempt": attempt, "returncode": proc.returncode, "ok": ok, "output_tail": output[-500:]}
        except Exception as exc:
            output = str(exc)
            ok = False
            result = {"attempt": attempt, "returncode": None, "ok": False, "output_tail": output[-500:]}
        attempts.append(result)
        append_log(
            tool_log,
            lock,
            f"[{now_text()}] ASIO validate attempt={attempt} ok={ok} detail={output[-300:].strip()}\n",
        )
        if ok:
            return {"ok": True, "attempts": attempts, "detail": "ASIO device validated"}
        if time.monotonic() >= deadline:
            return {"ok": False, "attempts": attempts, "detail": "timeout waiting for ASIO device"}
        time.sleep(interval)


def restart_windows_audio_service(tool_log: Path, lock: threading.Lock) -> dict[str, Any]:
    append_log(tool_log, lock, f"[{now_text()}] restart Windows Audio service for ASIO stream recovery\n")
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", "Restart-Service -Name Audiosrv -Force"],
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=60,
    )
    if proc.stdout:
        append_log(tool_log, lock, proc.stdout + "\n")
    if proc.returncode == 0:
        time.sleep(8.0)
    return {"ok": proc.returncode == 0, "returncode": proc.returncode, "output": proc.stdout}


def start_recording_with_retries(
    root: Path,
    pcm_path: Path,
    tool_log: Path,
    lock: threading.Lock,
    duration: int,
    retries: int,
    retry_wait: float,
    settle_seconds: float,
    recovery_on_failure: bool = False,
    recovery_wait_timeout: float = 30.0,
) -> tuple[subprocess.Popen | None, list[dict[str, Any]]]:
    attempts: list[dict[str, Any]] = []
    for attempt in range(1, retries + 1):
        proc = start_recording(root, pcm_path, tool_log, lock, duration)
        deadline = time.monotonic() + settle_seconds
        wrote_pcm = False
        while time.monotonic() < deadline:
            if pcm_path.exists() and pcm_path.stat().st_size > 0:
                wrote_pcm = True
                break
            if proc.poll() is not None:
                break
            time.sleep(0.2)
        if proc.poll() is None and wrote_pcm:
            attempts.append({"attempt": attempt, "started": True, "pid": proc.pid, "pcm_started": True})
            append_log(tool_log, lock, f"[{now_text()}] recorder started attempt={attempt} pid={proc.pid}\n")
            return proc, attempts
        if proc.poll() is None:
            proc.kill()
            exit_code = proc.wait(timeout=10)
            failed_reason = "recorder did not create pcm during startup settle window"
        else:
            exit_code = proc.returncode
            failed_reason = "recorder exited during startup settle window"
        attempt_result: dict[str, Any] = {
            "attempt": attempt,
            "started": False,
            "exit_code": exit_code,
            "reason": failed_reason,
        }
        append_log(
            tool_log,
            lock,
            (
                f"[{now_text()}] recorder failed to start attempt={attempt} "
                f"exit={exit_code} reason={failed_reason}; retrying full recorder start\n"
            ),
        )
        if attempt < retries:
            if recovery_on_failure:
                attempt_result["audio_service_recovery"] = restart_windows_audio_service(tool_log, lock)
                asio_wait = wait_for_asio_device(root, tool_log, lock, timeout=recovery_wait_timeout)
                attempt_result["asio_wait"] = asio_wait
                if not asio_wait["ok"]:
                    audio_recovery = restart_iflyrec_audio_device(tool_log, lock)
                    attempt_result["audio_recovery"] = audio_recovery
                    if audio_recovery["ok"]:
                        attempt_result["asio_wait_after_recovery"] = wait_for_asio_device(
                            root,
                            tool_log,
                            lock,
                            timeout=recovery_wait_timeout,
                        )
            attempts.append(attempt_result)
            time.sleep(retry_wait)
        else:
            attempts.append(attempt_result)
    return None, attempts


def restart_iflyrec_audio_device(tool_log: Path, lock: threading.Lock) -> dict[str, Any]:
    script = r"""
$dev = Get-PnpDevice -PresentOnly |
  Where-Object { $_.Status -eq 'OK' -and ($_.InstanceId -like 'USB\VID_152A&PID_85DC*' -or ($_.FriendlyName -eq 'iFlyRec USB Audio' -and $_.Class -eq 'iFlyRecUsbAudio_sc')) } |
  Select-Object -First 1
if (-not $dev) {
  Write-Output 'iFlyRec USB Audio present OK device not found'
  exit 2
}
Write-Output ("Restarting " + $dev.InstanceId)
pnputil /restart-device $dev.InstanceId
$rc = $LASTEXITCODE
if ($rc -ne 0) {
  exit $rc
}
for ($i = 0; $i -lt 30; $i++) {
  Start-Sleep -Milliseconds 500
  $ready = Get-PnpDevice -PresentOnly |
    Where-Object { $_.Status -eq 'OK' -and ($_.InstanceId -like 'USB\VID_152A&PID_85DC*' -or ($_.FriendlyName -eq 'iFlyRec USB Audio' -and $_.Class -eq 'iFlyRecUsbAudio_sc')) } |
    Select-Object -First 1
  if ($ready) {
    Write-Output ("Ready " + $ready.InstanceId)
    exit 0
  }
}
Write-Output 'iFlyRec USB Audio not ready after restart'
exit 3
"""
    append_log(tool_log, lock, f"[{now_text()}] restart iFlyRec USB Audio device for ASIO recovery\n")
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=60,
    )
    append_log(tool_log, lock, proc.stdout + "\n")
    # pnputil success text is localized on non-English Windows, so the exit code
    # is the stable signal here.
    ok = proc.returncode == 0
    if ok:
        time.sleep(5.0)
    return {"ok": ok, "returncode": proc.returncode, "output": proc.stdout}


def send_playback_with_root_fallback(
    host: ContinuousSerial,
    command: str,
    timeout: float,
    tool_log: Path,
    lock: threading.Lock,
) -> dict[str, Any]:
    attempts: list[dict[str, Any]] = []

    def send_and_wait(cmd: str) -> dict[str, Any]:
        since = time.monotonic()
        write_ok = host.write_line(cmd)
        deadline = time.monotonic() + timeout
        status = "timeout"
        detail = ""
        while time.monotonic() < deadline:
            text = host.text_since(since)
            if "Playing sample:" in text:
                status = "playing"
                detail = "found Playing sample:"
                break
            if "Unable to open file" in text or "Permission denied" in text:
                status = "open_failed"
                detail = text[-500:]
                break
            time.sleep(0.2)
        if status == "timeout":
            detail = f"timeout waiting for 'Playing sample:' after {cmd!r}"
        return {"command": cmd, "write_ok": write_ok, "status": status, "detail": detail}

    first = send_and_wait(command)
    attempts.append(first)
    if first["status"] == "playing":
        return {"ok": True, "attempts": attempts}

    if command.strip().startswith("tinyplay ") and first["status"] == "open_failed":
        fallback = "su 0 " + command.strip()
        append_log(tool_log, lock, f"[{now_text()}] playback command failed as shell; retrying with root: {fallback}\n")
        second = send_and_wait(fallback)
        attempts.append(second)
        return {"ok": second["status"] == "playing", "attempts": attempts}

    return {"ok": False, "attempts": attempts}


def main() -> int:
    parser = argparse.ArgumentParser(description="Power-cycle device, keep COM46/COM47 logs, record once, and analyze PCM.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--task-name", default=None)
    parser.add_argument("--duration", type=int, default=60)
    parser.add_argument("--command", default=DEFAULT_COMMAND)
    parser.add_argument("--csk-port", default=CSK_PORT)
    parser.add_argument("--csk-baud", type=int, default=CSK_BAUD)
    parser.add_argument("--host-port", default=HOST_PORT)
    parser.add_argument("--host-baud", type=int, default=HOST_BAUD)
    parser.add_argument("--power-port", default=POWER_PORT)
    parser.add_argument("--power-baud", type=int, default=POWER_BAUD)
    parser.add_argument("--max-power-retries", type=int, default=3)
    parser.add_argument("--off-wait", type=float, default=2.0)
    parser.add_argument("--boot-timeout", type=float, default=90.0)
    parser.add_argument("--stable-wait", type=float, default=10.0)
    parser.add_argument("--power-read-seconds", type=float, default=2.0)
    parser.add_argument("--host-audio-path", default="/data/sao.wav")
    parser.add_argument("--host-file-timeout", type=float, default=90.0)
    parser.add_argument("--recorder-start-retries", type=int, default=5)
    parser.add_argument("--recorder-retry-wait", type=float, default=5.0)
    parser.add_argument("--recorder-settle-seconds", type=float, default=3.0)
    parser.add_argument("--asio-recovery-timeout", type=float, default=30.0)
    parser.add_argument("--skip-audio-restart", action="store_true")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    record_dir = root / "record"
    record_dir.mkdir(parents=True, exist_ok=True)
    task_name = args.task_name or f"task_{datetime.now().strftime('%Y%m%d_%H%M%S')}_power_cycle_once"
    task_dir = record_dir / task_name
    task_dir.mkdir(parents=True, exist_ok=True)

    tool_log = task_dir / "tool.log"
    csk_log = task_dir / f"{safe_log_component(args.csk_port)}_CSK算法日志.log"
    host_log = task_dir / f"{safe_log_component(args.host_port)}_上位机播音串口.log"
    power_log = task_dir / f"{safe_log_component(args.power_port)}_上下电控制串口.log"
    log_lock = threading.Lock()
    tool_log.write_text(f"bootship power-cycle record task\nstarted={now_text()}\ntask={task_name}\n", encoding="utf-8")
    csk_log.write_text(f"CSK algorithm log\nport={args.csk_port}@{args.csk_baud}\nstarted={now_text()}\n", encoding="utf-8")
    host_log.write_text(f"Host playback serial log\nport={args.host_port}@{args.host_baud}\nstarted={now_text()}\n", encoding="utf-8")
    power_log.write_text(f"Power control serial log\nport={args.power_port}@{args.power_baud}\nstarted={now_text()}\n", encoding="utf-8")

    errors: list[str] = []
    summary: dict[str, Any] = {
        "task_dir": str(task_dir),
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
    }

    ports = available_ports()
    required_ports = [args.csk_port.upper(), args.host_port.upper(), args.power_port.upper()]
    missing = [port for port in required_ports if port not in ports]
    if missing:
        errors.append(f"missing serial ports: {missing}; available={sorted(ports)}")

    csk = ContinuousSerial(f"{args.csk_port}-CSK", args.csk_port, args.csk_baud, csk_log, log_lock)
    host = ContinuousSerial(f"{args.host_port}-HOST", args.host_port, args.host_baud, host_log, log_lock)

    try:
        csk.start()
        host.start()
        time.sleep(2.0)
        if missing:
            raise RuntimeError(errors[-1])

        tag = datetime.now().strftime("%Y%m%d_%H%M%S")
        power_result = power_cycle_with_retries(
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
        summary["power_cycle"] = power_result
        if not power_result["ok"]:
            errors.append("power cycle failed after full off+on retries")
            raise RuntimeError(errors[-1])

        append_log(
            tool_log,
            log_lock,
            (
                f"[{now_text()}] device reboot confirmed on {args.csk_port} "
                f"and {args.host_port}; stable wait {args.stable_wait}s\n"
            ),
        )
        time.sleep(args.stable_wait)

        file_ready = wait_for_host_file(
            host=host,
            file_path=args.host_audio_path,
            tag=datetime.now().strftime("%Y%m%d_%H%M%S"),
            timeout=args.host_file_timeout,
            tool_log=tool_log,
            lock=log_lock,
        )
        summary["host_audio_file"] = file_ready
        if not file_ready["ok"]:
            errors.append(f"host audio file not ready: {args.host_audio_path}")
            raise RuntimeError(errors[-1])

        if not args.skip_audio_restart:
            audio_restart = restart_iflyrec_audio_device(tool_log, log_lock)
            summary["audio_device_restart"] = audio_restart
            if not audio_restart["ok"]:
                errors.append("failed to restart iFlyRec USB Audio device before recording")
                raise RuntimeError(errors[-1])

        pcm_path = task_dir / f"01_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pcm"
        proc, recorder_start_attempts = start_recording_with_retries(
            root=root,
            pcm_path=pcm_path,
            tool_log=tool_log,
            lock=log_lock,
            duration=args.duration,
            retries=args.recorder_start_retries,
            retry_wait=args.recorder_retry_wait,
            settle_seconds=args.recorder_settle_seconds,
            recovery_on_failure=not args.skip_audio_restart,
            recovery_wait_timeout=args.asio_recovery_timeout,
        )
        summary["recorder_start_attempts"] = recorder_start_attempts
        if proc is None:
            errors.append("recorder failed to start after retries")
            raise RuntimeError(errors[-1])

        play_result = send_playback_with_root_fallback(host, args.command, timeout=8.0, tool_log=tool_log, lock=log_lock)
        summary["playback"] = play_result
        if not play_result["ok"]:
            errors.append(f"{args.host_port} did not return Playing sample:")

        try:
            exit_code = proc.wait(timeout=args.duration + 30)
        except subprocess.TimeoutExpired:
            proc.kill()
            exit_code = proc.wait(timeout=10)
            errors.append("recorder timed out and was killed")
        summary["recorder_exit_code"] = exit_code
        if exit_code != 0:
            errors.append(f"recorder exit code {exit_code}")

        pcm_exists = pcm_path.exists()
        pcm_size = pcm_path.stat().st_size if pcm_exists else -1
        summary["recording"] = {
            "pcm": str(pcm_path),
            "exists": pcm_exists,
            "size_bytes": pcm_size,
            "expected_bytes": EXPECTED_BYTES_60S if args.duration == 60 else None,
        }
        if not pcm_exists:
            errors.append(f"recording missing: {pcm_path}")
        elif args.duration == 60 and pcm_size != EXPECTED_BYTES_60S:
            errors.append(f"recording size {pcm_size} != {EXPECTED_BYTES_60S}")

        if pcm_exists:
            analysis_module = load_analysis_module(root)
            template = analysis_module.compute_metrics(root / "record" / "20260424_153045.pcm")
            analysis = analysis_module.analyze_recording(pcm_path, template)
            summary["analysis"] = {
                "ok": analysis.get("ok"),
                "reasons": analysis.get("reasons", []),
                "metrics": analysis_module.compact_metrics(analysis["metrics"]) if analysis.get("metrics") else None,
            }
            if not analysis.get("ok"):
                errors.extend(analysis.get("reasons", []))

        final_marker = f"FINAL_READY_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        final_since = time.monotonic()
        host.write_line(f"echo {final_marker}")
        final_ready = host.wait_for_text(final_marker, timeout=3.0, since=final_since)
        summary["final_host_ready"] = {"ok": final_ready.ok, "detail": final_ready.detail}
        if not final_ready.ok:
            errors.append(f"final {args.host_port} echo failed; device may be unresponsive")
    except Exception as exc:
        errors.append(str(exc))
        append_log(tool_log, log_lock, f"[{now_text()}] ERROR {exc}\n")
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

    # Deduplicate while preserving order.
    deduped_errors: list[str] = []
    for error in errors:
        if error and error not in deduped_errors:
            deduped_errors.append(error)
    summary["ok"] = not deduped_errors
    summary["errors"] = deduped_errors
    write_json(task_dir / "summary.json", summary)

    err_path = task_dir / "errRecord.txt"
    if deduped_errors:
        target = summary.get("recording", {}).get("pcm", str(task_dir))
        err_path.write_text(f"{target}\t" + "; ".join(deduped_errors) + "\n", encoding="utf-8")
        append_log(tool_log, log_lock, f"[{now_text()}] TASK FAILED errors={deduped_errors}\n")
    elif err_path.exists():
        err_path.unlink()
        append_log(tool_log, log_lock, f"[{now_text()}] TASK PASSED\n")
    else:
        append_log(tool_log, log_lock, f"[{now_text()}] TASK PASSED\n")

    print(json.dumps({"task_dir": str(task_dir), "ok": summary["ok"], "errors": deduped_errors}, ensure_ascii=False))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
