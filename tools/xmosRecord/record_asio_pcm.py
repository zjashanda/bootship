#!/usr/bin/env python3
from __future__ import annotations

import argparse
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

import pyaudio

DEFAULT_DEVICE_NAME = "iFlyRec USB Audio ASIO Driver"
DEFAULT_HOST_API_NAME = "ASIO"
DEFAULT_SAMPLE_RATE = 48000
DEFAULT_CHANNELS = 8
DEFAULT_BIT_DEPTH = 16
DEFAULT_FRAMES_PER_BUFFER = 4800
DEFAULT_OUTPUT_DIR = "."
DEVICE_RECHECK_INTERVAL_SECONDS = 1.0
STATUS_UPDATE_INTERVAL_SECONDS = 1.0

BIT_DEPTH_TO_FORMAT = {
    8: pyaudio.paUInt8,
    16: pyaudio.paInt16,
    24: pyaudio.paInt24,
    32: pyaudio.paInt32,
}


class RecorderError(RuntimeError):
    pass


@dataclass(frozen=True)
class DeviceSelection:
    index: int
    name: str
    host_api_index: int
    host_api_name: str
    max_input_channels: int


def configure_console() -> None:
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def normalize_name(value: str) -> str:
    return "".join(re.findall(r"[a-z0-9]+", value.lower()))


def format_byte_count(byte_count: int) -> str:
    units = ("B", "KB", "MB", "GB", "TB")
    size = float(byte_count)
    for unit in units:
        if size < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{byte_count} B"


def format_elapsed_time(seconds: float) -> str:
    total_seconds = max(0, int(seconds))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    if minutes > 0:
        return f"{minutes:02d}:{secs:02d}"
    return f"{secs:02d}s"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Record raw PCM audio from an ASIO input device. "
            "Defaults match iFlyRec USB Audio ASIO Driver: 48 kHz, 8 channels, 16-bit."
        )
    )
    parser.add_argument(
        "--device-name",
        default=DEFAULT_DEVICE_NAME,
        help=f"ASIO input device name or substring. Default: {DEFAULT_DEVICE_NAME!r}",
    )
    parser.add_argument(
        "--device-index",
        type=int,
        help="Use a specific PortAudio device index instead of device-name matching.",
    )
    parser.add_argument(
        "--sample-rate",
        type=int,
        default=DEFAULT_SAMPLE_RATE,
        help=f"Sample rate in Hz. Default: {DEFAULT_SAMPLE_RATE}",
    )
    parser.add_argument(
        "--channels",
        type=int,
        default=DEFAULT_CHANNELS,
        help=f"Input channel count. Default: {DEFAULT_CHANNELS}",
    )
    parser.add_argument(
        "--bit-depth",
        type=int,
        choices=sorted(BIT_DEPTH_TO_FORMAT),
        default=DEFAULT_BIT_DEPTH,
        help=f"PCM bit depth. Default: {DEFAULT_BIT_DEPTH}",
    )
    parser.add_argument(
        "--duration",
        type=float,
        help="Recording duration in seconds. Omit or use 0 for continuous recording.",
    )
    parser.add_argument(
        "-o",
        "--output",
        "--name",
        dest="output",
        help="Output file path or file name. Default: start timestamp with .pcm suffix.",
    )
    parser.add_argument(
        "--output-dir",
        default=DEFAULT_OUTPUT_DIR,
        help=f"Directory for the default timestamp file. Default: {DEFAULT_OUTPUT_DIR!r}",
    )
    parser.add_argument(
        "--frames-per-buffer",
        type=int,
        default=DEFAULT_FRAMES_PER_BUFFER,
        help=f"Frames per read. Default: {DEFAULT_FRAMES_PER_BUFFER}",
    )
    parser.add_argument(
        "--list-devices",
        action="store_true",
        help="List input devices visible to PortAudio/PyAudio and exit.",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Check that the target ASIO device and format are available, then exit.",
    )
    return parser


def sanitize_args(args: argparse.Namespace, parser: argparse.ArgumentParser) -> argparse.Namespace:
    if args.sample_rate <= 0:
        parser.error("--sample-rate must be > 0")
    if args.channels <= 0:
        parser.error("--channels must be > 0")
    if args.frames_per_buffer <= 0:
        parser.error("--frames-per-buffer must be > 0")
    if args.duration is not None:
        if args.duration < 0:
            parser.error("--duration must be >= 0")
        if args.duration == 0:
            args.duration = None
    return args


def get_host_api_name(pa: pyaudio.PyAudio, host_api_index: int) -> str:
    return str(pa.get_host_api_info_by_index(host_api_index)["name"])


def format_supported(
    pa: pyaudio.PyAudio,
    device_index: int,
    channels: int,
    sample_rate: int,
    audio_format: int,
) -> None:
    try:
        pa.is_format_supported(
            sample_rate,
            input_device=device_index,
            input_channels=channels,
            input_format=audio_format,
        )
    except ValueError as exc:
        raise RecorderError(
            f"Requested format is not supported by the device: "
            f"{sample_rate} Hz, {channels} channels, {exc}."
        ) from exc


def select_device(
    pa: pyaudio.PyAudio,
    device_name: str,
    device_index: Optional[int],
) -> DeviceSelection:
    requested_name = normalize_name(device_name)
    candidates: list[tuple[int, DeviceSelection]] = []

    for index in range(pa.get_device_count()):
        info = pa.get_device_info_by_index(index)
        host_api_name = get_host_api_name(pa, int(info["hostApi"]))
        if host_api_name.lower() != DEFAULT_HOST_API_NAME.lower():
            continue
        if int(info["maxInputChannels"]) <= 0:
            continue

        selection = DeviceSelection(
            index=index,
            name=str(info["name"]),
            host_api_index=int(info["hostApi"]),
            host_api_name=host_api_name,
            max_input_channels=int(info["maxInputChannels"]),
        )

        if device_index is not None:
            if index == device_index:
                return selection
            continue

        current_name = normalize_name(selection.name)
        if not requested_name:
            candidates.append((2, selection))
            continue
        if current_name == requested_name:
            candidates.append((0, selection))
        elif requested_name in current_name or current_name in requested_name:
            candidates.append((1, selection))

    if device_index is not None:
        raise RecorderError(
            f"ASIO input device index {device_index} was not found. "
            f"Use --list-devices to inspect available inputs."
        )
    if candidates:
        candidates.sort(key=lambda item: (item[0], item[1].index))
        return candidates[0][1]

    raise RecorderError(
        f"No ASIO input device matched {device_name!r}. "
        f"Use --list-devices to inspect available inputs."
    )


def validate_device(
    pa: pyaudio.PyAudio,
    selection: DeviceSelection,
    channels: int,
    sample_rate: int,
    audio_format: int,
) -> None:
    info = pa.get_device_info_by_index(selection.index)
    if int(info["maxInputChannels"]) < channels:
        raise RecorderError(
            f"Device {selection.name!r} only exposes {int(info['maxInputChannels'])} "
            f"input channels, but {channels} were requested."
        )

    host_api_name = get_host_api_name(pa, int(info["hostApi"]))
    if host_api_name.lower() != DEFAULT_HOST_API_NAME.lower():
        raise RecorderError(
            f"Device {selection.name!r} is no longer under the ASIO host API."
        )

    format_supported(
        pa=pa,
        device_index=selection.index,
        channels=channels,
        sample_rate=sample_rate,
        audio_format=audio_format,
    )


def device_available(pa: pyaudio.PyAudio, selection: DeviceSelection) -> bool:
    target_name = normalize_name(selection.name)
    for index in range(pa.get_device_count()):
        info = pa.get_device_info_by_index(index)
        if int(info["maxInputChannels"]) <= 0:
            continue
        host_api_name = get_host_api_name(pa, int(info["hostApi"]))
        if host_api_name.lower() != selection.host_api_name.lower():
            continue
        if normalize_name(str(info["name"])) == target_name:
            return True
    return False


def build_output_path(output: Optional[str], output_dir: str, started_at: datetime) -> Path:
    if output:
        path = Path(output)
    else:
        filename = f"{started_at.strftime('%Y%m%d_%H%M%S')}.pcm"
        path = Path(output_dir) / filename

    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    return path


def list_devices(pa: pyaudio.PyAudio) -> None:
    print("Input devices visible to PortAudio/PyAudio:")
    for index in range(pa.get_device_count()):
        info = pa.get_device_info_by_index(index)
        if int(info["maxInputChannels"]) <= 0:
            continue
        host_api_name = get_host_api_name(pa, int(info["hostApi"]))
        print(
            f"[{index}] host_api={host_api_name} "
            f"inputs={int(info['maxInputChannels'])} "
            f"default_rate={int(info['defaultSampleRate'])} "
            f"name={info['name']}"
        )


def record(args: argparse.Namespace) -> Path:
    pa = pyaudio.PyAudio()
    stream = None
    recorded_frames = 0
    started_at = datetime.now()
    audio_format = BIT_DEPTH_TO_FORMAT[args.bit_depth]
    sample_width = pa.get_sample_size(audio_format)
    bytes_per_frame = sample_width * args.channels
    total_frames_target = None
    progress_line_active = False

    try:
        selection = select_device(
            pa=pa,
            device_name=args.device_name,
            device_index=args.device_index,
        )
        validate_device(
            pa=pa,
            selection=selection,
            channels=args.channels,
            sample_rate=args.sample_rate,
            audio_format=audio_format,
        )

        if args.duration is not None:
            total_frames_target = int(round(args.duration * args.sample_rate))

        output_path = build_output_path(
            output=args.output,
            output_dir=args.output_dir,
            started_at=started_at,
        )

        stream = pa.open(
            format=audio_format,
            channels=args.channels,
            rate=args.sample_rate,
            input=True,
            input_device_index=selection.index,
            frames_per_buffer=args.frames_per_buffer,
        )

        print(
            f"Recording started: device={selection.name!r}, host_api={selection.host_api_name}, "
            f"sample_rate={args.sample_rate}, channels={args.channels}, "
            f"bit_depth={args.bit_depth}, output={str(output_path)!r}"
        )
        if total_frames_target is None:
            print("Mode: continuous recording. Press Ctrl+C to stop.")
        else:
            print(f"Mode: fixed duration {args.duration:.3f} seconds.")

        next_recheck = time.monotonic() + DEVICE_RECHECK_INTERVAL_SECONDS
        next_status_update = time.monotonic()
        with output_path.open("wb") as file_obj:
            try:
                while True:
                    if total_frames_target is not None:
                        remaining_frames = total_frames_target - recorded_frames
                        if remaining_frames <= 0:
                            break
                        frames_to_read = min(args.frames_per_buffer, remaining_frames)
                    else:
                        frames_to_read = args.frames_per_buffer

                    try:
                        chunk = stream.read(frames_to_read, exception_on_overflow=False)
                    except KeyboardInterrupt:
                        raise
                    except Exception as exc:
                        raise RecorderError(
                            f"Recording stopped because the stream failed. "
                            f"The ASIO device may have been disconnected: {exc}"
                        ) from exc

                    if len(chunk) != frames_to_read * bytes_per_frame:
                        raise RecorderError(
                            "Recording stopped because the stream returned an unexpected "
                            f"chunk size: expected {frames_to_read * bytes_per_frame} bytes, "
                            f"got {len(chunk)} bytes."
                        )

                    file_obj.write(chunk)
                    recorded_frames += frames_to_read

                    now = time.monotonic()
                    if now >= next_status_update:
                        file_obj.flush()
                        written_bytes = recorded_frames * bytes_per_frame
                        recorded_seconds = recorded_frames / args.sample_rate
                        print(
                            "\r"
                            f"Recording... elapsed={format_elapsed_time(recorded_seconds):>8} "
                            f"size={format_byte_count(written_bytes):>10} "
                            f"({written_bytes:,} bytes)",
                            end="",
                            flush=True,
                        )
                        progress_line_active = True
                        next_status_update = now + STATUS_UPDATE_INTERVAL_SECONDS

                    if now >= next_recheck:
                        if not device_available(pa, selection):
                            raise RecorderError(
                                "Recording stopped because the ASIO device is no longer available."
                            )
                        next_recheck = now + DEVICE_RECHECK_INTERVAL_SECONDS
            except BaseException:
                if progress_line_active:
                    print()
                raise

        if progress_line_active:
            print()

        file_size = output_path.stat().st_size
        recorded_seconds = recorded_frames / args.sample_rate
        print(
            f"Recording finished: frames={recorded_frames}, "
            f"seconds={recorded_seconds:.3f}, bytes={file_size}."
        )
        return output_path
    finally:
        if stream is not None:
            try:
                stream.stop_stream()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass
        pa.terminate()


def run(args: argparse.Namespace) -> int:
    pa = pyaudio.PyAudio()
    try:
        if args.list_devices:
            list_devices(pa)
            return 0

        audio_format = BIT_DEPTH_TO_FORMAT[args.bit_depth]
        selection = select_device(
            pa=pa,
            device_name=args.device_name,
            device_index=args.device_index,
        )
        validate_device(
            pa=pa,
            selection=selection,
            channels=args.channels,
            sample_rate=args.sample_rate,
            audio_format=audio_format,
        )
        print(
            f"Device validated: index={selection.index}, name={selection.name!r}, "
            f"host_api={selection.host_api_name}, max_inputs={selection.max_input_channels}."
        )
    finally:
        pa.terminate()

    if args.validate_only:
        return 0

    record(args)
    return 0


def main() -> int:
    configure_console()
    parser = build_parser()
    args = sanitize_args(parser.parse_args(), parser)
    try:
        return run(args)
    except KeyboardInterrupt:
        print("Recording interrupted by user.", file=sys.stderr)
        return 130
    except RecorderError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
