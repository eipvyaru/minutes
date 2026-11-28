"""Inspect and normalize supported local media without using network inputs."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from hashlib import file_digest
import json
from pathlib import Path
import re
import subprocess
from threading import Event, Thread
import time
import wave

MAX_UPLOAD_BYTES = 2_000_000_000
MAX_DURATION_SECONDS = 120 * 60
MAX_SEGMENT_BYTES = 8 * 1024 * 1024
SAMPLE_RATE = 16_000
SAMPLE_BYTES = 2
OUTPUT_BYTES = SAMPLE_RATE * SAMPLE_BYTES * (MAX_DURATION_SECONDS + 1)
DEMUXERS = "mp3,mov,mp4,m4a,3gp,3g2,mj2,matroska,webm"
TARGET_SAMPLES = 55 * SAMPLE_RATE
SEARCH_SAMPLES = 15 * SAMPLE_RATE
OVERLAP_SAMPLES = 3 * SAMPLE_RATE // 2
PADDING_SAMPLES = 15 * SAMPLE_RATE // 100


class MediaError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class ProcessingStopped(Exception):
    """A processing job was deleted, expired or interrupted by shutdown."""


@dataclass(frozen=True)
class Metadata:
    format: str
    duration_ms: int
    has_video: bool


@dataclass(frozen=True)
class Segment:
    index: int
    start_ms: int
    end_ms: int
    sha256: str
    bytes: int
    overlap_ms: int


@dataclass(frozen=True)
class Tools:
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"

    def ready(self) -> bool:
        from shutil import which

        return bool(which(self.ffmpeg) and which(self.ffprobe))


def _run(
    argv: list[str], code: str, timeout: int, stopped: Callable[[], bool],
) -> tuple[bytes, bytes]:
    if stopped():
        raise ProcessingStopped
    try:
        process = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise MediaError("media_unavailable", "Инструменты обработки медиа недоступны.") from exc

    deadline = time.monotonic() + timeout
    overflow = Event()
    stdout, stderr = bytearray(), bytearray()

    def drain(pipe, output: bytearray, limit: int) -> None:
        with pipe:
            while chunk := pipe.read(65_536):
                if len(output) + len(chunk) > limit:
                    overflow.set()
                    return
                output.extend(chunk)

    readers = [
        Thread(target=drain, args=(process.stdout, stdout, 1 << 20)),
        Thread(target=drain, args=(process.stderr, stderr, 8 << 20)),
    ]
    for reader in readers:
        reader.start()
    try:
        while process.poll() is None:
            if stopped():
                raise ProcessingStopped
            if overflow.is_set():
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MediaError("media_timeout", "Истекло время обработки файла.")
            try:
                process.wait(timeout=min(0.5, remaining))
            except subprocess.TimeoutExpired:
                pass
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        for reader in readers:
            reader.join()
    if overflow.is_set() or process.returncode:
        raise MediaError(code, "Не удалось прочитать или обработать медиафайл.")
    return bytes(stdout), bytes(stderr)


def _seconds(raw: object) -> Decimal | None:
    try:
        result = Decimal(str(raw))
    except InvalidOperation:
        return None
    return result if result.is_finite() and result > 0 else None


def inspect_media(path: Path, tools: Tools, stopped: Callable[[], bool]) -> Metadata:
    size = path.stat().st_size
    if size == 0:
        raise MediaError("empty_file", "Загружен пустой файл.")
    if size > MAX_UPLOAD_BYTES:
        raise MediaError("file_too_large", "Размер файла превышает 2 ГБ.")

    stdout, _ = _run([
        tools.ffprobe, "-v", "error", "-max_alloc", "67108864", "-max_streams", "32",
        "-protocol_whitelist", "file", "-format_whitelist", DEMUXERS,
        "-show_entries",
        "format=format_name,duration:format_tags=major_brand:stream=codec_type:stream_disposition=attached_pic",
        "-of", "json", "-i", str(path.resolve()),
    ], "invalid_media", 45, stopped)
    try:
        info = json.loads(stdout)
        streams = info["streams"]
        format_names = set(info["format"]["format_name"].split(","))
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise MediaError("invalid_media", "Формат медиафайла не распознан.") from exc

    has_audio = any(stream.get("codec_type") == "audio" for stream in streams)
    has_video = any(
        stream.get("codec_type") == "video"
        and not stream.get("disposition", {}).get("attached_pic")
        for stream in streams
    )
    if not has_audio:
        raise MediaError("no_audio_track", "В файле нет аудиодорожки.")
    if "mp3" in format_names:
        media_format = "mp3"
    elif "mov" in format_names and re.fullmatch(
        r"iso[m2-9]|mp4[12]|M4[ABVP] |avc1|dash|MSNV|F4[AV] ",
        info["format"].get("tags", {}).get("major_brand", ""),
    ):
        media_format = "mp4" if has_video else "m4a"
    elif "webm" in format_names and _is_webm(path):
        media_format = "webm"
    else:
        raise MediaError("unsupported_format", "Поддерживаются MP3, M4A, MP4 и WebM.")

    duration = _seconds(info["format"].get("duration"))
    if duration is not None and duration > MAX_DURATION_SECONDS:
        raise MediaError("duration_too_long", "Длительность файла превышает 120 минут.")
    return Metadata(media_format, int(duration * 1000) if duration else 0, has_video)


def _is_webm(path: Path) -> bool:
    # FFprobe reports Matroska and WebM under the same demuxer name. Check the
    # EBML DocType in the bounded header before accepting the shared demuxer.
    with path.open("rb") as stream:
        header = stream.read(4096)
    return header.startswith(b"\x1a\x45\xdf\xa3") and b"\x42\x82\x84webm" in header


def _silences(log: bytes, samples: int) -> list[tuple[int, int]]:
    regions = []
    start = None
    for event, value in re.findall(
        rb"silence_(start|end):\s*(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", log,
    ):
        point = min(samples, max(0, int(Decimal(value.decode("ascii")) * SAMPLE_RATE)))
        if event == b"start":
            start = point
        elif start is not None:
            if point > start:
                regions.append((start, point))
            start = None
    if start is not None and samples > start:
        regions.append((start, samples))
    return regions


def segment_windows(
    samples: int, silences: list[tuple[int, int]],
) -> Iterator[tuple[int, int, int]]:
    start = overlap = 0
    while samples - start > TARGET_SAMPLES:
        target = start + TARGET_SAMPLES
        earliest = target - SEARCH_SAMPLES
        candidates = []
        for silence_start, silence_end in silences:
            lower = max(earliest, silence_start + PADDING_SAMPLES)
            upper = min(target, silence_end - PADDING_SAMPLES)
            if lower <= upper:
                midpoint = (silence_start + silence_end) // 2
                candidates.append(min(upper, max(lower, midpoint)))
        cut = max(candidates) if candidates else target
        yield start, cut, overlap
        overlap = 0 if candidates else OVERLAP_SAMPLES
        start = cut - overlap
    if start < samples:
        yield start, samples, overlap


def process_media(
    path: Path, output: Path, tools: Tools, stopped: Callable[[], bool],
) -> tuple[dict, list[dict]]:
    metadata = inspect_media(path, tools, stopped)
    normalized = output / "normalized.wav"
    created = []
    finished = False
    try:
        _, detection = _run([
            tools.ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-v", "info", "-xerror",
            "-max_alloc", "67108864", "-filter_threads", "1", "-threads", "1",
            "-protocol_whitelist", "file", "-format_whitelist", DEMUXERS,
            "-i", str(path.resolve()), "-map", "0:a:0", "-vn", "-sn", "-dn",
            "-ac", "1", "-ar", str(SAMPLE_RATE), "-af", "silencedetect=n=-40dB:d=0.35",
            "-c:a", "pcm_s16le", "-threads", "1", "-t", str(MAX_DURATION_SECONDS + 1),
            "-fs", str(OUTPUT_BYTES), "-y", str(normalized.resolve()),
        ], "invalid_media", 45 * 60, stopped)
        with wave.open(str(normalized), "rb") as audio:
            samples = audio.getnframes()
            if samples == 0:
                raise MediaError("empty_audio", "В медиафайле нет декодируемого звука.")
            if samples > MAX_DURATION_SECONDS * SAMPLE_RATE:
                raise MediaError("duration_too_long", "Длительность файла превышает 120 минут.")
            if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) != (
                SAMPLE_RATE, 1, SAMPLE_BYTES,
            ):
                raise MediaError("invalid_audio", "Не удалось нормализовать аудиодорожку.")

            silences = _silences(detection, samples)
            segments = []
            for index, (start, end, overlap) in enumerate(segment_windows(samples, silences)):
                if stopped():
                    raise ProcessingStopped
                audio.setpos(start)
                frames = audio.readframes(end - start)
                if len(frames) != (end - start) * SAMPLE_BYTES:
                    raise MediaError("invalid_audio", "Нормализованная аудиодорожка повреждена.")
                segment = output / f"{index}.wav"
                created.append(segment)
                with wave.open(str(segment), "wb") as wav:
                    wav.setparams((1, SAMPLE_BYTES, SAMPLE_RATE, 0, "NONE", "not compressed"))
                    wav.writeframes(frames)
                size = segment.stat().st_size
                if size > MAX_SEGMENT_BYTES:
                    raise MediaError("segment_too_large", "Аудиофрагмент превышает 8 МиБ.")
                with segment.open("rb") as stream:
                    digest = file_digest(stream, "sha256").hexdigest()
                segments.append(asdict(Segment(
                    index, start * 1000 // SAMPLE_RATE, (end * 1000 + SAMPLE_RATE - 1) // SAMPLE_RATE,
                    digest, size, overlap * 1000 // SAMPLE_RATE,
                )))
        # WebM streams can omit duration. The decoded audio gives the fallback.
        data = asdict(metadata)
        if not data["duration_ms"]:
            data["duration_ms"] = (samples * 1000 + SAMPLE_RATE - 1) // SAMPLE_RATE
        finished = True
        return data, segments
    except (EOFError, wave.Error) as exc:
        raise MediaError("invalid_audio", "Нормализованная аудиодорожка повреждена.") from exc
    finally:
        normalized.unlink(missing_ok=True)
        if not finished:
            for segment in created:
                segment.unlink(missing_ok=True)
