import contextlib
import datetime
import json
import math
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
import urllib.parse
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired
from typing import Any, Callable, Dict, List, Tuple

import log
import settings
from common import threaded
from iso639 import languages as _iso639_languages
from pymediainfo import MediaInfo
from subtitles import get_subtitle_language


def _resolve_subtitle_language(raw: str) -> Tuple[str, str]:
    """Resolve a raw language code (the suffix of a VTT filename) to a
    ``(BCP-47 code, human-readable name)`` pair for HLS ``EXT-X-MEDIA`` tags.

    Safari's native HLS player derives the subtitle menu label from the
    ``LANGUAGE`` attribute and renders anything it doesn't recognise — ``und``,
    a 3-letter ISO 639-2 code like ``eng``, or an unparseable tail — as
    "Unknown". It expects a BCP-47 tag, so map known codes down to their
    2-letter ISO 639-1 form and provide a readable ``NAME``.

    Returns ``("", "Unknown")`` when the language is undetermined.
    """
    code = (raw or "").strip().lower()
    if not code or code in ("und", "unknown", "unk"):
        return "", "Unknown"
    if code == "pb":  # OpenSubtitles' Brazilian Portuguese code is not ISO 639.
        code = "pt"
    # MediaInfo usually emits a 2/3-letter code, but can emit a full name
    # ("English"); try code lookups first, then a name lookup.
    for key, value in (
        ("part1", code),
        ("part2b", code),
        ("part2t", code),
        ("part3", code),
        ("name", code.title()),
    ):
        try:
            # iso639's Language object exposes .part1/.part2b/.name dynamically;
            # its type stub doesn't declare them, so treat it as Any.
            lang: Any = _iso639_languages.get(**{key: value})
        except KeyError:
            continue
        return (lang.part1 or lang.part2b or code), lang.name
    # Not a recognised code; pass it through unchanged so a valid tag the
    # parser simply didn't know still reaches the player.
    return code, code.upper()


def _recursive_filepaths(dir_name: str) -> List[str]:
    list_of_file: List[str] = os.listdir(dir_name)
    all_files: List[str] = []
    for entry in list_of_file:
        full_path: str = os.path.join(dir_name, entry)
        if os.path.isdir(full_path):
            all_files = all_files + _recursive_filepaths(full_path)
        else:
            all_files.append(full_path)
    return all_files


def get_sub_tracks(filepath: str) -> List[Tuple[int, str]]:
    media_info: Any = MediaInfo.parse(filepath)
    return [
        (int(t.streamorder), t.language or "en")
        for t in [
            t for t in media_info.tracks if t.track_type == "Text" and "Picture" not in (t.codec_id_info or "")
        ]
        if t.streamorder
    ]


def _extract_subtitles_as_vtt(filepath: str, output_dir: str) -> Any:
    basename: str = os.path.basename(filepath)
    filename_without_extension: str = os.path.splitext(basename)[0]
    sub_tracks: List[Tuple[int, str]] = get_sub_tracks(filepath)
    args: List[str] = ["ffmpeg", "-nostdin", "-v", "quiet", "-i", filepath]
    for (i, lang) in sub_tracks:
        args += [
            "-map", f"0:{i}",
            os.path.join(output_dir, f"{filename_without_extension}.{i}_{lang}.vtt"),
        ]
    return Popen(args)


def _cleanup_pre_emitted_vtts(output_dir: str, output_filepath: str) -> None:
    """Drop the SRT→VTT files that _run_subtitle_download pre-emits to make
    subtitles available during HLS playback.

    Once MP4 conversion has baked external SRTs into the MP4 and
    _extract_subtitles_as_vtt has written indexed "{stem}.{idx}_{lang}.vtt"
    files, the pre-emitted "{stem}_{lang}.vtt" files are duplicates with the
    same language tag — the browser surfaces both <track> elements
    simultaneously and the user sees subs rendered twice. Only delete when
    the indexed extraction actually produced output, so a failed extraction
    doesn't leave the picker empty.
    """
    stem = os.path.splitext(os.path.basename(output_filepath))[0]
    indexed_re = re.compile(re.escape(stem) + r"\.\d+_.+\.vtt$")
    pre_emitted_re = re.compile(re.escape(stem) + r"_.+\.vtt$")
    try:
        files = os.listdir(output_dir)
    except OSError:
        return
    if not any(indexed_re.fullmatch(f) for f in files):
        return
    for f in files:
        if pre_emitted_re.fullmatch(f):
            with contextlib.suppress(OSError):
                os.remove(os.path.join(output_dir, f))


def _incomplete_path(output_filepath: str) -> str:
    output_extension: str = os.path.splitext(output_filepath)[1]
    return f"{output_filepath}{settings.INCOMPLETE_POSTFIX}{output_extension}"


def _conversion_failed_marker(output_filepath: str) -> str:
    return output_filepath + ".failed"


def is_conversion_failed(output_filepath: str) -> bool:
    # On disk, like HLSStreamer's marker, so a file whose conversion failed is
    # not re-converted on every heartbeat or after a daemon restart.
    return os.path.isfile(_conversion_failed_marker(output_filepath))


def clear_conversion_failed(output_filepath: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(_conversion_failed_marker(output_filepath))


def _log_tail(log_path: str) -> str:
    """ffmpeg's messages from a conversion log, minus the duration header and
    -stats progress lines."""
    try:
        with open(log_path, errors="replace") as f:
            lines = f.read().splitlines()[1:]
    except OSError:
        return ""
    return " | ".join(line.strip() for line in lines if line.strip() and "time=" not in line)[-1000:]


def _ffprobe_stream_codecs(filepath: str, stream_type: str) -> List[str] | None:
    """Returns ffprobe `codec_name` for every stream of the given type
    ("a" for audio, "v" for video). Returns `None` when ffprobe fails (timeout,
    missing binary, non-zero exit) so callers can distinguish probe failure
    from a file that genuinely has no streams of that type."""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", stream_type,
                "-show_entries", "stream=codec_name",
                "-of", "default=nw=1:nk=1",
                filepath,
            ],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (TimeoutExpired, OSError) as e:
        log.debug(f"ffprobe failed for {filepath} ({stream_type}): {e}")
        return None
    if result.returncode != 0:
        log.debug(
            f"ffprobe non-zero exit ({result.returncode}) for {filepath} ({stream_type}): {result.stderr.strip()}"
        )
        return None
    return [c.strip().lower() for c in result.stdout.splitlines() if c.strip()]


def _video_codec_passthrough(codec: str) -> bool:
    """True when the video codec is browser-compatible inside MP4 and can be
    stream-copied. Accepts both ffprobe `codec_name` ("h264", "hevc") and
    MediaInfo `format` ("AVC", "HEVC")."""
    codec = codec.lower()
    return any(s in codec for s in ("h264", "h265", "avc", "hevc", "av1"))


def _convert_file_to_mp4(input_filepath: str, output_filepath: str, subtitle_filepaths: List[Tuple[str | None, str]] | None = None) -> Any:
    if subtitle_filepaths is None:
        subtitle_filepaths = []
    media_info: Any = MediaInfo.parse(input_filepath)
    # Codec detection via ffprobe — MediaInfo's `format` strings vary across
    # containers (e.g. "AAC LC", "MPEG-4 Audio") and miss codecs entirely on
    # partial/unusual files, which would force a needless transcode. Fall back
    # to MediaInfo if ffprobe is unavailable or errors out.
    audio_codecs: List[str] | None = _ffprobe_stream_codecs(input_filepath, "a")
    video_codecs: List[str] | None = _ffprobe_stream_codecs(input_filepath, "v")
    if audio_codecs is None:
        audio_codecs = [
            t.format.lower() for t in media_info.tracks if t.track_type == "Audio" and t.format
        ]
    if video_codecs is None:
        video_codecs = [
            t.format.lower() for t in media_info.tracks if t.track_type == "Video" and t.format
        ]
    needs_audio_conversion: bool = bool(audio_codecs) and not any("aac" in c for c in audio_codecs)
    needs_video_conversion: bool = (
        settings.CONVERT_VIDEO
        and bool(video_codecs)
        and not any(_video_codec_passthrough(c) for c in video_codecs)
    )
    is_hevc: bool = any(("hevc" in c or "h265" in c) for c in video_codecs)
    has_picture_subs: bool = (
        len(
            [
                t
                for t in media_info.tracks
                if t.track_type == "Text"
                and "Picture" in (t.codec_id_info or "")
            ]
        )
        > 0
    )
    n_sub_tracks: int = (
        len([t for t in media_info.tracks if t.track_type == "Text"])
        if not has_picture_subs
        else 0
    )

    log_path = f"{output_filepath}{settings.LOG_POSTFIX}"
    if media_info.tracks:
        try:
            duration: Any = next(t.duration for t in media_info.tracks if t.duration)
            duration_int: int | None = int(round(float(duration) / 1000))
        except StopIteration:
            duration_int = None
        with open(log_path, "w") as f:
            f.write(f"{duration_int}\r")

    args: List[str] = ["ffmpeg", "-nostdin", "-threads", "0", "-i", input_filepath]
    for (_, fn) in subtitle_filepaths:
        args += ["-f", "srt", "-i", fn]
    args += ["-map", "0:v?", "-map", "0:a?"]
    if n_sub_tracks > 0:
        args += ["-map", "0:s?"]
    if needs_audio_conversion:
        args += ["-acodec", "aac", "-aac_coder", "fast", "-ab", settings.AAC_BITRATE, "-ac", str(settings.AAC_CHANNELS)]
    else:
        args += ["-acodec", "copy"]
    if needs_video_conversion:
        # VIDEO_CONVERSION_PARAMS is operator-supplied (not user-controlled);
        # split with shlex so multi-token params like "libx264 -preset ultrafast"
        # become separate argv entries.
        args += ["-vcodec", *shlex.split(settings.VIDEO_CONVERSION_PARAMS)]
    else:
        args += ["-vcodec", "copy"]
    for i in range(1, len(subtitle_filepaths) + 1):
        args += ["-map", f"{i}?"]
    for i, (lang, _) in enumerate(subtitle_filepaths):
        if lang is not None:
            args += [f"-metadata:s:s:{i + n_sub_tracks}", f"language={lang}"]
    args += ["-c:s", "mov_text"]
    # mov_text tracks otherwise get a 0x0 track size and text box, which
    # Safari/AVFoundation lays cues out against, pushing them off-centre.
    # Sizing the track to the video frame makes the (0,0,0,0) tx3g text box
    # mean "whole frame", so cues sit centred at the bottom.
    video_track: Any = next(
        (t for t in media_info.tracks if t.track_type == "Video" and t.width and t.height),
        None,
    )
    if video_track is not None:
        args += ["-s:s", f"{int(video_track.width)}x{int(video_track.height)}"]
    # `-v error` rather than quiet: when ffmpeg exits non-zero its reason must
    # land in the log, or a failed conversion leaves nothing to diagnose.
    args += ["-movflags", "faststart", "-v", "error", "-stats"]
    if is_hevc:
        args += ["-tag:v", "hvc1"]
    args.append(_incomplete_path(output_filepath))

    # Append ffmpeg's stderr to the same log file the duration was written to.
    # Popen dups the fd, so the parent can close immediately after spawn.
    with open(log_path, "a") as log_f:
        return Popen(args, stderr=log_f, stdout=DEVNULL)


def get_conversion_progress(filepath: str) -> float:
    log_filepath: str = f"{filepath}{settings.LOG_POSTFIX}"
    if os.path.isfile(log_filepath):
        with open(log_filepath) as f:
            lines: List[str] = f.readlines()
            first_line: str = lines[0]
            duration: int = int(first_line)
            # Error lines can follow the last -stats line, so take the latest
            # line that carries a timestamp rather than simply the last one.
            current_duration_match = next(
                (
                    m
                    for m in (
                        re.search(r"time=\s*(\d\d\:\d\d\:\d\d)\s*", line)
                        for line in reversed(lines)
                    )
                    if m
                ),
                None,
            )
            if current_duration_match:
                current_duration_str: str = current_duration_match.group(1)
                current_duration_struct = time.strptime(
                    current_duration_str.split(",")[0], "%H:%M:%S"
                )
                current_duration_seconds: float = datetime.timedelta(
                    hours=current_duration_struct.tm_hour,
                    minutes=current_duration_struct.tm_min,
                    seconds=current_duration_struct.tm_sec,
                ).total_seconds()
                return current_duration_seconds / duration
    return 0.0


PIPE_READ_CHUNK = 256 * 1024  # 256KB chunks for pipe feeder

# Containers that support sequential reading from a pipe (no seeking needed)
PIPE_FRIENDLY_EXTENSIONS = {".mkv", ".avi", ".ts", ".mpg", ".mpeg"}

# ISO-BMFF containers (MP4) are only sequentially pipe-readable when their
# `moov` box precedes `mdat` ("faststart"). moov-at-end files can't be demuxed
# from a forward-only stream — ffmpeg would have to seek to EOF for the index,
# which a pipe can't do — so those fall back to download-then-convert.
PROBE_EXTENSIONS = {".mp4"}


# Container boxes on the path to the chunk-offset tables
# (moov→trak→mdia→minf→stbl). When relocating moov we only recurse into these,
# so a leaf box whose payload happens to contain "stco"/"co64" byte sequences is
# never misparsed as a real box.
_MP4_CONTAINER_BOXES = frozenset({b"moov", b"trak", b"mdia", b"minf", b"stbl"})


def _read_box_header(buf: bytes | bytearray, offset: int) -> Tuple[int, bytes, int] | None:
    """Parse an ISO-BMFF box header at `offset` in `buf`.

    Returns (box_size, box_type, header_len) or None if there aren't enough
    bytes for a full header. box_size is the total box size including the
    header; 0 ("extends to end of container") is returned as-is for the caller
    to interpret.
    """
    if offset + 8 > len(buf):
        return None
    size = int.from_bytes(buf[offset:offset + 4], "big")
    box_type = bytes(buf[offset + 4:offset + 8])
    header_len = 8
    if size == 1:
        if offset + 16 > len(buf):
            return None
        size = int.from_bytes(buf[offset + 8:offset + 16], "big")
        header_len = 16
    return size, box_type, header_len


def _mp4_head_layout(filepath: str, available_bytes: int) -> Dict[str, int | str] | None:
    """Classify an MP4's top-level layout from its downloaded prefix.

    Walks only the top-level box headers within the first `available_bytes`
    contiguous bytes (cheap header reads, never the multi-MB mdat payload), so
    it's safe to call mid-download. Returns:
      - {"mode": "direct"} when `moov` precedes `mdat` (faststart — pipe as-is)
      - {"mode": "remux", "mdat_start": int, "mdat_end": int} when `mdat`
        precedes `moov` (moov-at-end — needs the faststart remux)
      - None when the layout can't be determined yet or is malformed.
    """
    try:
        with open(filepath, "rb") as f:
            offset = 0
            # Bound the walk; real layouts reach moov/mdat within a handful of
            # top-level boxes (ftyp, optional free/wide, then mdat or moov).
            for _ in range(64):
                if offset + 8 > available_bytes:
                    return None
                f.seek(offset)
                header = f.read(8)
                if len(header) < 8:
                    return None
                size = int.from_bytes(header[:4], "big")
                box_type = header[4:8]
                header_len = 8
                if size == 1:
                    if offset + 16 > available_bytes:
                        return None
                    large = f.read(8)
                    if len(large) < 8:
                        return None
                    size = int.from_bytes(large, "big")
                    header_len = 16
                if box_type == b"moov":
                    return {"mode": "direct"}
                if box_type == b"mdat":
                    # mdat size 0 (extends to EOF) would put moov nowhere — and
                    # a corrupt size we can't trust to locate the tail.
                    if size < header_len:
                        return None
                    return {"mode": "remux", "mdat_start": offset, "mdat_end": offset + size}
                if size < header_len:
                    return None
                offset += size
    except OSError:
        return None
    return None


def is_pipe_streamable(filepath: str, available_bytes: int) -> bool:
    """Whether `filepath` can be HLS-streamed by feeding it sequentially into
    ffmpeg's stdin as-is. Always-friendly containers qualify by extension; MP4
    only when faststart (moov before mdat), probed against the downloaded prefix.
    """
    ext = os.path.splitext(filepath)[1].lower()
    if ext in PIPE_FRIENDLY_EXTENSIONS:
        return True
    if ext in PROBE_EXTENSIONS:
        layout = _mp4_head_layout(filepath, available_bytes)
        return layout is not None and layout["mode"] == "direct"
    return False


def mp4_remux_layout(filepath: str, available_bytes: int) -> Tuple[int, int] | None:
    """For a moov-at-end MP4, return (mdat_start, mdat_end) — the byte range of
    the mdat box, located purely from the downloaded prefix. The region after
    mdat_end holds the moov index, which the caller fetches (out of order) and
    relocates ahead of mdat via build_faststart_preamble. Returns None for
    faststart MP4s, non-MP4s, or layouts that can't yet be determined.
    """
    if os.path.splitext(filepath)[1].lower() not in PROBE_EXTENSIONS:
        return None
    layout = _mp4_head_layout(filepath, available_bytes)
    if layout is None or layout["mode"] != "remux":
        return None
    return int(layout["mdat_start"]), int(layout["mdat_end"])


def _extract_moov(tail: bytes) -> bytes | None:
    """Find and return the full `moov` box within `tail` (the bytes following
    mdat). Skips any free/skip/wide padding between mdat and moov."""
    offset = 0
    for _ in range(64):
        hdr = _read_box_header(tail, offset)
        if hdr is None:
            return None
        size, box_type, header_len = hdr
        if box_type == b"moov":
            if size < header_len or offset + size > len(tail):
                return None
            return bytes(tail[offset:offset + size])
        if size < header_len:
            return None
        offset += size
        if offset >= len(tail):
            return None
    return None


def _rewrite_stco(buf: bytearray, start: int, end: int, delta: int) -> bool:
    """Add `delta` to every 32-bit chunk offset in an stco box body. Returns
    False if any offset would overflow 32 bits (would require widening to
    co64, which changes moov's size) — the caller bails to download-then-convert."""
    if start + 8 > end:  # version/flags (4) + entry_count (4)
        return False
    count = int.from_bytes(buf[start + 4:start + 8], "big")
    pos = start + 8
    for _ in range(count):
        if pos + 4 > end:
            return False
        value = int.from_bytes(buf[pos:pos + 4], "big") + delta
        if value > 0xFFFFFFFF:
            return False
        buf[pos:pos + 4] = value.to_bytes(4, "big")
        pos += 4
    return True


def _rewrite_co64(buf: bytearray, start: int, end: int, delta: int) -> bool:
    """Add `delta` to every 64-bit chunk offset in a co64 box body."""
    if start + 8 > end:
        return False
    count = int.from_bytes(buf[start + 4:start + 8], "big")
    pos = start + 8
    for _ in range(count):
        if pos + 8 > end:
            return False
        value = int.from_bytes(buf[pos:pos + 8], "big") + delta
        if value > (1 << 64) - 1:
            return False
        buf[pos:pos + 8] = value.to_bytes(8, "big")
        pos += 8
    return True


def _rewrite_boxes(buf: bytearray, start: int, end: int, delta: int) -> bool:
    """Recurse the box tree in [start, end), shifting stco/co64 offsets by
    `delta`. Recurses only into known container boxes."""
    offset = start
    while offset + 8 <= end:
        hdr = _read_box_header(buf, offset)
        if hdr is None:
            return False
        size, box_type, header_len = hdr
        box_end = end if size == 0 else offset + size
        if size != 0 and (size < header_len or box_end > end):
            return False
        inner = offset + header_len
        if box_type in _MP4_CONTAINER_BOXES:
            ok = _rewrite_boxes(buf, inner, box_end, delta)
        elif box_type == b"stco":
            ok = _rewrite_stco(buf, inner, box_end, delta)
        elif box_type == b"co64":
            ok = _rewrite_co64(buf, inner, box_end, delta)
        else:
            ok = True
        if not ok:
            return False
        if size == 0:
            break
        offset = box_end
    return True


def build_faststart_preamble(
    filepath: str, mdat_start: int, mdat_end: int, file_size: int
) -> bytes | None:
    """Build the bytes to feed before the mdat box so a moov-at-end MP4 streams
    as faststart: the leading boxes [0:mdat_start] (ftyp etc.) followed by the
    relocated moov with its chunk offsets shifted by +len(moov) (since mdat now
    sits that many bytes later). The tail [mdat_end:file_size] must already be
    downloaded. Returns None for unsupported layouts (no moov, or a 32-bit stco
    table that would overflow and need a co64 upgrade)."""
    try:
        with open(filepath, "rb") as f:
            f.seek(0)
            pre_mdat = f.read(mdat_start)
            if len(pre_mdat) < mdat_start:
                return None
            f.seek(mdat_end)
            tail = f.read(file_size - mdat_end)
    except OSError:
        return None
    if len(tail) < file_size - mdat_end:
        return None
    moov = _extract_moov(tail)
    if moov is None:
        return None
    hdr = _read_box_header(moov, 0)
    if hdr is None or hdr[1] != b"moov":
        return None
    # mdat shifts later by exactly len(moov) bytes, so every chunk offset that
    # points into mdat must grow by the same amount.
    delta = len(moov)
    buf = bytearray(moov)
    if not _rewrite_boxes(buf, hdr[2], len(buf), delta):
        return None
    return pre_mdat + bytes(buf)


def _detect_video_codec(filepath: str) -> str:
    """Detect video codec from file. Returns 'hevc', 'h264', etc.

    Uses ffprobe as the primary detector — it parses MKV/Matroska partial
    files more reliably than MediaInfo, which can miss the codec when the
    Tracks element hasn't fully landed yet at the start-of-stream threshold.
    Falls back to MediaInfo, then to "h264" as a last resort.
    """
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=codec_name",
                "-of", "default=nw=1:nk=1",
                filepath,
            ],
            capture_output=True, text=True, timeout=15, check=False,
        )
        codec = result.stdout.strip().lower()
        if codec:
            if "hevc" in codec or "h265" in codec:
                return "hevc"
            if "h264" in codec or "avc" in codec:
                return "h264"
            return codec
    except (TimeoutExpired, OSError):
        pass
    try:
        media_info: Any = MediaInfo.parse(filepath)
        for t in media_info.tracks:
            if t.track_type == "Video" and t.format:
                fmt = t.format.lower()
                if "hevc" in fmt or "h265" in fmt:
                    return "hevc"
                if "avc" in fmt or "h264" in fmt:
                    return "h264"
                return fmt
    except Exception:
        pass
    return "h264"


def _detect_audio_codec(filepath: str) -> str:
    """Detect audio codec from file. Returns 'aac', 'ac3', etc."""
    try:
        media_info: Any = MediaInfo.parse(filepath)
        for t in media_info.tracks:
            if t.track_type == "Audio" and t.format:
                return t.format.lower()
    except Exception:
        pass
    return ""


def _probe_audio_streams(filepath: str) -> List[Dict[str, Any]] | None:
    """Return ``{"codec", "language", "default"}`` for every audio stream, in
    stream order, or ``None`` when ffprobe fails."""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "a",
                "-show_entries", "stream=codec_name:stream_tags=language:stream_disposition=default",
                "-of", "json",
                filepath,
            ],
            capture_output=True, text=True, timeout=15, check=False,
        )
        if result.returncode != 0:
            return None
        streams = json.loads(result.stdout).get("streams", [])
    except (TimeoutExpired, OSError, ValueError):
        return None
    return [
        {
            "codec": str(s.get("codec_name") or "").lower(),
            "language": str((s.get("tags") or {}).get("language") or ""),
            "default": bool((s.get("disposition") or {}).get("default")),
        }
        for s in streams
    ]


def build_hls_command(
    output_dir: str,
    m3u8_filename: str,
    video_tag: str,
    audio_codec: str,
    audio_streams: List[Dict[str, Any]] | None,
) -> Tuple[List[str], List[str]]:
    """Build the HLS ffmpeg command.

    Returns ``(command, media_playlist_paths)``. A source with a single audio
    track muxes it into the video segments and writes one media playlist at
    ``m3u8_filename``. A source with several audio tracks writes each as its
    own HLS audio rendition (EXT-X-MEDIA:TYPE=AUDIO) so players can switch
    between them; ffmpeg then writes a master playlist at ``m3u8_filename``
    and the media playlists next to it.
    """
    segment_prefix = os.path.splitext(m3u8_filename)[0]
    m3u8_path = os.path.join(output_dir, m3u8_filename)
    hls_time = str(settings.HLS_SEGMENT_DURATION)
    head = [
        "ffmpeg", "-nostdin",
        "-i", "pipe:0",
        # ffmpeg's default per-output-type stream selection auto-maps
        # the input's subtitle track and emits WebVTT segments next to
        # the video segments (named "{stem}{N}.vtt"). We surface
        # subtitles separately via the master playlist, so disable
        # subtitle output here to keep the segment dir clean.
        "-sn",
    ]
    hls_args = [
        "-hls_playlist_type", "event",
        "-f", "hls",
        "-hls_segment_type", "fmp4",
        "-hls_time", hls_time,
        "-hls_init_time", hls_time,
    ]

    if not audio_streams or len(audio_streams) < 2:
        # Copy audio when source is already AAC; otherwise transcode. The
        # aac_adtstoasc bitstream filter is needed when feeding ADTS-AAC
        # (typical of .ts) into an fMP4 segment, but is harmless on
        # transcode output too.
        if "aac" in audio_codec:
            audio_args = ["-c:a", "copy", "-bsf:a", "aac_adtstoasc"]
        else:
            audio_args = [
                "-acodec", "aac",
                "-ab", settings.AAC_BITRATE,
                "-ac", str(settings.AAC_CHANNELS),
                "-bsf:a", "aac_adtstoasc",
            ]
        cmd = [
            *head,
            "-vcodec", "copy",
            *audio_args,
            "-tag:v", video_tag,
            *hls_args,
            "-hls_fmp4_init_filename", f"{segment_prefix}_init.mp4",
            "-hls_segment_filename", os.path.join(output_dir, f"{segment_prefix}_seg_%04d.m4s"),
            m3u8_path,
        ]
        return cmd, [m3u8_path]

    # "V" skips attached pictures (cover art), which MKVs often carry as v:0.
    maps = ["-map", "0:V:0"]
    codec_args = ["-c:v", "copy", "-tag:v", video_tag]
    default_index = next((i for i, s in enumerate(audio_streams) if s["default"]), 0)
    variants = ["v:0,agroup:aud,name:video"]
    for i, stream in enumerate(audio_streams):
        maps += ["-map", f"0:a:{i}"]
        if "aac" in stream["codec"]:
            codec_args += [f"-c:a:{i}", "copy"]
        else:
            codec_args += [
                f"-c:a:{i}", "aac",
                f"-b:a:{i}", settings.AAC_BITRATE,
                f"-ac:a:{i}", str(settings.AAC_CHANNELS),
            ]
        variant = f"a:{i},agroup:aud,name:audio{i}"
        # -var_stream_map is split on spaces and commas; skip odd tags.
        if re.fullmatch(r"[A-Za-z-]{2,}", stream["language"]) and stream["language"] != "und":
            variant += f",language:{stream['language']}"
        if i == default_index:
            variant += ",default:yes"
        variants.append(variant)
    cmd = [
        *head,
        *maps,
        *codec_args,
        "-bsf:a", "aac_adtstoasc",
        *hls_args,
        # Write playlists via rename so the master never appears half-written.
        # ffmpeg writes the master only once every rendition playlist exists,
        # so its presence still means the stream is ready to play.
        "-hls_flags", "temp_file",
        "-hls_fmp4_init_filename", f"{segment_prefix}_%v_init.mp4",
        "-hls_segment_filename", os.path.join(output_dir, f"{segment_prefix}_%v_seg_%04d.m4s"),
        "-master_pl_name", m3u8_filename,
        "-var_stream_map", " ".join(variants),
        os.path.join(output_dir, f"{segment_prefix}_%v.m3u8"),
    ]
    media_playlists = [
        os.path.join(output_dir, f"{segment_prefix}_{name}.m3u8")
        for name in ["video", *(f"audio{i}" for i in range(len(audio_streams)))]
    ]
    return cmd, media_playlists


class VideoConverter:
    def __init__(self) -> None:
        self.file_conversions: Dict[str, bool] = {}
        self._reservation_lock = threading.Lock()
        # Optional hook fired when a conversion starts or finishes
        self.on_state_change: Callable[[], None] | None = None

    def _notify(self) -> None:
        callback = self.on_state_change
        if callback:
            callback()

    def convert_file(self, input_filepath: str, output_filepath: str) -> None:
        # Reserve the slot before spawning the worker: checked inside the
        # thread, two heartbeats could both pass the check before either
        # recorded the conversion, and two ffmpegs would write the same file.
        with self._reservation_lock:
            if len(self.file_conversions.keys()) >= settings.MAX_PARALLEL_CONVERSIONS:
                return
            if self.file_conversions.get(output_filepath):
                return
            self.file_conversions[output_filepath] = True
        try:
            self._run_conversion(input_filepath, output_filepath)
        except BaseException:
            # The worker's finally never runs if its thread couldn't start;
            # free the slot so a later heartbeat can retry.
            with self._reservation_lock, contextlib.suppress(KeyError):
                del self.file_conversions[output_filepath]
            raise

    @threaded
    @log.catch_and_log_exceptions
    def _run_conversion(self, input_filepath: str, output_filepath: str) -> None:
        try:
            self._notify()

            output_dir: str = os.path.dirname(output_filepath)
            os.makedirs(output_dir, exist_ok=True)

            # Gather subtitle files
            basename: str = os.path.basename(input_filepath)
            filename_without_extension: str = os.path.splitext(basename)[0]

            subtitle_filepaths: List[Tuple[str | None, str]] = [
                (get_subtitle_language(os.path.basename(filepath)), filepath)
                for filepath in _recursive_filepaths(os.path.dirname(input_filepath))
                if (os.path.basename(filepath).lower()).startswith(
                    filename_without_extension.lower()
                )
                and filepath.endswith(".srt")
            ]

            conversion: Any = _convert_file_to_mp4(
                input_filepath, output_filepath, subtitle_filepaths=subtitle_filepaths
            )
            conversion.wait()

            if conversion.returncode != 0:
                reason = _log_tail(output_filepath + settings.LOG_POSTFIX)
                raise Exception(
                    f"Conversion failed for {input_filepath} (ffmpeg exit {conversion.returncode}): {reason}"
                )

            # Atomic publish: ffmpeg wrote to the .incomplete path; rename now
            # that we know the encode succeeded. Replaces the previous shell
            # `&&` chain with mv.
            os.replace(_incomplete_path(output_filepath), output_filepath)

            _extract_subtitles_as_vtt(output_filepath, output_dir).wait()
            _cleanup_pre_emitted_vtts(output_dir, output_filepath)

        except Exception:
            # Without this a failure that never wrote the .incomplete output
            # reads as "waiting for conversion" again, and every heartbeat
            # re-runs the same failing ffmpeg.
            with contextlib.suppress(OSError), open(_conversion_failed_marker(output_filepath), "w"):
                pass
            raise

        finally:
            with contextlib.suppress(KeyError):
                del self.file_conversions[output_filepath]
            self._notify()


class HLSStreamer:
    def __init__(self) -> None:
        # Maps m3u8 path → live ffmpeg Popen, so streams can be terminated when
        # the underlying torrent goes away (orphan-prevention).
        self.active_streams: Dict[str, Popen[bytes]] = {}
        # Paths currently being deliberately stopped (torrent removed, etc).
        # Used to suppress the failure-marking branch in _run_stream so a
        # forced shutdown isn't recorded as an unrecoverable codec failure.
        self._stopping: set[str] = set()
        self._reservation_lock = threading.Lock()

    @staticmethod
    def _failed_marker(m3u8_path: str) -> str:
        return m3u8_path + ".failed"

    @classmethod
    def is_failed(cls, m3u8_path: str) -> bool:
        # Marker is on disk so the verdict survives daemon restarts — otherwise
        # a known-bad-codec file would re-prompt ▶ every time the daemon comes up.
        return os.path.isfile(cls._failed_marker(m3u8_path))

    @classmethod
    def mark_failed(cls, m3u8_path: str) -> None:
        with contextlib.suppress(OSError), open(cls._failed_marker(m3u8_path), "w"):
            pass

    @classmethod
    def clear_failed(cls, m3u8_path: str) -> None:
        with contextlib.suppress(OSError):
            os.remove(cls._failed_marker(m3u8_path))

    def stop(self, m3u8_path: str) -> None:
        with self._reservation_lock:
            if m3u8_path not in self.active_streams:
                return
            # Record the request even if the Popen hasn't been registered yet,
            # so the start path (below) can honor it as soon as proc is created.
            self._stopping.add(m3u8_path)
            proc = self.active_streams.get(m3u8_path)
        if proc:
            with contextlib.suppress(Exception):
                proc.terminate()

    def stop_under(self, output_dir: str) -> None:
        norm = os.path.normpath(output_dir) + os.sep
        with self._reservation_lock:
            paths = [p for p in self.active_streams if os.path.normpath(p).startswith(norm)]
        for p in paths:
            self.stop(p)

    def start_stream(
        self,
        input_filepath: str,
        output_dir: str,
        get_sequential_bytes: Callable[[], int],
        total_file_size: int,
        m3u8_filename: str = "stream.m3u8",
        remux_mdat: Tuple[int, int] | None = None,
        is_range_downloaded: Callable[[int, int], bool] | None = None,
        is_abandoned: Callable[[], bool] | None = None,
        request_window: Callable[[int], None] | None = None,
    ) -> bool:
        """Reserve a stream slot synchronously and kick off ffmpeg in a thread.

        Returns True if a stream is now active (newly started or already running),
        False if capacity is exhausted.

        When `remux_mdat` (mdat_start, mdat_end) is given, the input is a
        moov-at-end MP4: the streamer waits for the trailing moov to download
        (probed via `is_range_downloaded`), relocates it ahead of mdat, and
        feeds the synthesized faststart stream into ffmpeg.

        `is_abandoned` (optional) is polled by the feeder; when it returns True
        the stream is stopped and its slot freed — used to reap streams whose
        viewers have all gone away (no .failed marker, so a later viewer can
        restart it).

        `request_window(offset)` (optional) asks the torrent layer to
        deadline-rush the byte window starting at `offset`; the feeders call it
        as they advance so contiguous data keeps forming without torrent-wide
        sequential downloading.
        """
        m3u8_path = os.path.join(output_dir, m3u8_filename)
        if self.is_failed(m3u8_path):
            return False
        with self._reservation_lock:
            # Use `in` (not truthiness) — placeholder reservations sit in the
            # dict as None between start_stream and Popen creation, and a
            # truthy check would let a duplicate caller re-enter that window.
            if m3u8_path in self.active_streams:
                return True
            if len(self.active_streams) >= settings.MAX_PARALLEL_HLS_STREAMS:
                return False
            # Placeholder reservation; replaced with real Popen inside _run_stream.
            self.active_streams[m3u8_path] = None  # type: ignore[assignment]
        self._run_stream(
            input_filepath,
            output_dir,
            get_sequential_bytes,
            total_file_size,
            m3u8_filename,
            m3u8_path,
            remux_mdat,
            is_range_downloaded,
            is_abandoned,
            request_window,
        )
        return True

    @threaded
    @log.catch_and_log_exceptions
    def _run_stream(
        self,
        input_filepath: str,
        output_dir: str,
        get_sequential_bytes: Callable[[], int],
        total_file_size: int,
        m3u8_filename: str,
        m3u8_path: str,
        remux_mdat: Tuple[int, int] | None = None,
        is_range_downloaded: Callable[[int, int], bool] | None = None,
        is_abandoned: Callable[[], bool] | None = None,
        request_window: Callable[[int], None] | None = None,
    ) -> None:
        try:
            os.makedirs(output_dir, exist_ok=True)

            stderr_log_path = os.path.join(output_dir, m3u8_filename + ".log")

            # Moov-at-end MP4: wait for the prioritized trailing moov to land,
            # then relocate it ahead of mdat. Done before codec detection so
            # ffprobe can read the (now-present) moov, and before spawning
            # ffmpeg so a build failure costs nothing.
            preamble: bytes | None = None
            if remux_mdat is not None:
                preamble = self._await_remux_preamble(
                    input_filepath, total_file_size, remux_mdat, is_range_downloaded, m3u8_path
                )
                if preamble is None:
                    return  # _await_remux_preamble handled marking/cleanup

            # Detect video codec for proper tagging
            video_codec = _detect_video_codec(input_filepath)
            video_tag = "hvc1" if video_codec == "hevc" else "avc1"

            # Every audio track becomes its own rendition, as the MP4
            # conversion keeps every track; ffmpeg alone would pick one.
            ffmpeg_cmd, media_playlists = build_hls_command(
                output_dir,
                m3u8_filename,
                video_tag,
                _detect_audio_codec(input_filepath),
                _probe_audio_streams(input_filepath),
            )

            with open(stderr_log_path, "w") as stderr_log:
                proc = Popen(ffmpeg_cmd, stdin=PIPE, stdout=DEVNULL, stderr=stderr_log)
                # Register the live process and honor any stop request that
                # arrived before Popen was created (start_stream reserves the
                # slot synchronously, the Popen itself is created here).
                with self._reservation_lock:
                    self.active_streams[m3u8_path] = proc
                    pending_stop = m3u8_path in self._stopping
                if pending_stop:
                    with contextlib.suppress(Exception):
                        proc.terminate()
                if preamble is not None and remux_mdat is not None:
                    feeder = threading.Thread(
                        target=self._remux_feeder,
                        args=(input_filepath, proc, get_sequential_bytes, preamble,
                              remux_mdat[0], remux_mdat[1], m3u8_path, is_abandoned,
                              request_window),
                    )
                else:
                    feeder = threading.Thread(
                        target=self._pipe_feeder,
                        args=(input_filepath, proc, get_sequential_bytes, total_file_size, m3u8_path, is_abandoned, request_window),
                    )
                feeder.start()
                feeder.join()
                # Bounded wait: once the feeder closes stdin, ffmpeg should
                # flush and exit within seconds. If it hangs (broken stream,
                # internal deadlock) the slot would otherwise be held forever
                # — only stop_under from torrent removal could free it. Mark
                # intentional before terminating so a forced kill isn't
                # recorded as an unrecoverable codec failure.
                try:
                    proc.wait(timeout=30)
                except TimeoutExpired:
                    log.debug(f"HLS ffmpeg did not exit 30s after stdin close, terminating: {m3u8_path}")
                    with self._reservation_lock:
                        self._stopping.add(m3u8_path)
                    with contextlib.suppress(Exception):
                        proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except TimeoutExpired:
                        with contextlib.suppress(Exception):
                            proc.kill()
                        with contextlib.suppress(Exception):
                            proc.wait(timeout=5)

            if proc.returncode != 0:
                with self._reservation_lock:
                    intentional = m3u8_path in self._stopping
                if not intentional:
                    with open(stderr_log_path) as f:
                        stderr = f.read()
                    print(f"HLS conversion failed for {input_filepath}: exit code {proc.returncode}: {stderr[-500:]}")
                    # Persist a failure marker so the frontend stops surfacing
                    # the ▶ button — even across restarts.
                    self.mark_failed(m3u8_path)
                # Drop the partial playlists either way: an event playlist
                # without ENDLIST will hang players that try to play it later.
                for path in {m3u8_path, *media_playlists}:
                    with contextlib.suppress(OSError):
                        os.remove(path)
                return

            # Finalize each media playlist: switch EVENT→VOD and append ENDLIST
            for path in media_playlists:
                if not os.path.isfile(path):
                    continue
                with open(path) as f:
                    content = f.read()
                if "#EXT-X-ENDLIST" not in content:
                    content = content.replace("#EXT-X-PLAYLIST-TYPE:EVENT", "#EXT-X-PLAYLIST-TYPE:VOD")
                    content += "#EXT-X-ENDLIST\n"
                    with open(path, "w") as f:
                        f.write(content)

            # Stream finished cleanly — drop the now-uninteresting stderr log.
            with contextlib.suppress(OSError):
                os.remove(stderr_log_path)

            # Extract embedded subtitles as VTT from the original file
            if os.path.isfile(input_filepath):
                with contextlib.suppress(Exception):
                    _extract_subtitles_as_vtt(input_filepath, output_dir).wait()

        finally:
            with self._reservation_lock:
                self.active_streams.pop(m3u8_path, None)
                self._stopping.discard(m3u8_path)

    def _pipe_feeder(
        self,
        filepath: str,
        proc: Popen,  # type: ignore[type-arg]
        get_sequential_bytes: Callable[[], int],
        total_file_size: int,
        m3u8_path: str,
        is_abandoned: Callable[[], bool] | None = None,
        request_window: Callable[[int], None] | None = None,
    ) -> None:
        bytes_written = 0
        # Re-request a fresh prefetch window once the previous one is half
        # consumed (0 → the first window is requested immediately).
        next_window_request_at = 0
        last_stall_rerush = 0.0
        try:
            while not os.path.isfile(filepath):
                if proc.poll() is not None:
                    return
                time.sleep(0.5)

            # Initialize the stall clock only after the input file exists —
            # waiting for libtorrent to materialize the file isn't a stall.
            last_progress_time = time.monotonic()

            with open(filepath, "rb") as f:
                while True:
                    if proc.poll() is not None:
                        break

                    # No viewer has polled this file's status for a while —
                    # stop and free the slot instead of feeding a stream
                    # nobody is watching for the rest of the download.
                    if is_abandoned is not None and is_abandoned():
                        log.debug(f"HLS stream abandoned (no viewer polls for {settings.HLS_VIEWER_TIMEOUT}s): {m3u8_path}")
                        self.stop(m3u8_path)
                        return

                    if request_window is not None and bytes_written >= next_window_request_at:
                        request_window(bytes_written)
                        next_window_request_at = bytes_written + settings.HLS_PREFETCH_BYTES // 2

                    available = get_sequential_bytes()
                    # Cap by current on-disk size: the piece estimator can run
                    # ahead of bytes flushed to the file, and reading past EOF
                    # would otherwise spin in a tight retry loop.
                    with contextlib.suppress(OSError):
                        available = min(available, os.path.getsize(filepath))

                    if available <= bytes_written:
                        now = time.monotonic()
                        # Piece deadlines are best-effort — libtorrent drops
                        # ones it can't meet. Without a re-rush, one dropped
                        # deadline stalls the frontier until the watchdog kills
                        # the stream; re-request the window while stalled.
                        if (
                            request_window is not None
                            and now - last_progress_time > 15
                            and now - last_stall_rerush > 15
                        ):
                            request_window(bytes_written)
                            last_stall_rerush = now
                        # Watchdog: if the torrent has been making no progress
                        # for HLS_STALL_TIMEOUT, free the slot. Routed through
                        # self.stop() so _run_stream's intentional-exit path
                        # handles cleanup (no .failed marker — torrent might
                        # recover later and the user can ▶ again).
                        if now - last_progress_time > settings.HLS_STALL_TIMEOUT:
                            log.debug(f"HLS stream stalled ({settings.HLS_STALL_TIMEOUT}s no progress): {m3u8_path}")
                            self.stop(m3u8_path)
                            return
                        time.sleep(0.5)
                        continue

                    to_read = available - bytes_written
                    hit_eof = False
                    while to_read > 0:
                        chunk_size = min(to_read, PIPE_READ_CHUNK)
                        data = f.read(chunk_size)
                        if not data:
                            hit_eof = True
                            break
                        try:
                            proc.stdin.write(data)  # type: ignore[union-attr]
                            proc.stdin.flush()  # type: ignore[union-attr]
                        except BrokenPipeError:
                            return
                        bytes_written += len(data)
                        to_read -= len(data)
                        last_progress_time = time.monotonic()

                    if hit_eof:
                        time.sleep(0.5)
                        continue

                    if bytes_written >= total_file_size and available >= total_file_size:
                        break

        finally:
            with contextlib.suppress(Exception):
                proc.stdin.close()  # type: ignore[union-attr]

    def _await_remux_preamble(
        self,
        input_filepath: str,
        total_file_size: int,
        remux_mdat: Tuple[int, int],
        is_range_downloaded: Callable[[int, int], bool] | None,
        m3u8_path: str,
    ) -> bytes | None:
        """Wait for the prioritized trailing moov to download, then build the
        relocated ftyp+moov' preamble. Returns the preamble, or None after
        handling cleanup: a stall/stop times out silently (no .failed marker,
        torrent may be slow and the user can retry); an unsupported layout is
        marked failed so the ▶ button stops surfacing it."""
        mdat_start, mdat_end = remux_mdat
        deadline = time.monotonic() + settings.HLS_STALL_TIMEOUT
        while True:
            with self._reservation_lock:
                if m3u8_path in self._stopping:
                    return None
            ready = False
            if is_range_downloaded is not None:
                with contextlib.suppress(Exception):
                    ready = is_range_downloaded(mdat_end, total_file_size)
            if ready:
                break
            if time.monotonic() > deadline:
                log.debug(f"HLS remux: moov tail not downloaded within timeout: {m3u8_path}")
                with self._reservation_lock:
                    self._stopping.add(m3u8_path)
                return None
            time.sleep(0.5)

        preamble = build_faststart_preamble(input_filepath, mdat_start, mdat_end, total_file_size)
        if preamble is None:
            print(f"HLS remux: unsupported moov layout for {input_filepath}")
            self.mark_failed(m3u8_path)
        return preamble

    def _remux_feeder(
        self,
        filepath: str,
        proc: Popen,  # type: ignore[type-arg]
        get_sequential_bytes: Callable[[], int],
        preamble: bytes,
        mdat_start: int,
        mdat_end: int,
        m3u8_path: str,
        is_abandoned: Callable[[], bool] | None = None,
        request_window: Callable[[int], None] | None = None,
    ) -> None:
        """Feed ffmpeg a synthesized faststart stream: the relocated
        ftyp+moov' preamble, then the original mdat box streamed sequentially as
        it downloads. The trailing original moov is skipped — it's already in
        the preamble."""
        try:
            try:
                proc.stdin.write(preamble)  # type: ignore[union-attr]
                proc.stdin.flush()  # type: ignore[union-attr]
            except BrokenPipeError:
                return

            file_pos = mdat_start
            # See _pipe_feeder: rolling prefetch window, keyed on file_pos.
            next_window_request_at = 0
            last_stall_rerush = 0.0
            last_progress_time = time.monotonic()
            with open(filepath, "rb") as f:
                f.seek(mdat_start)
                while True:
                    if proc.poll() is not None:
                        break

                    # Same viewer-liveness reaping as _pipe_feeder.
                    if is_abandoned is not None and is_abandoned():
                        log.debug(f"HLS remux stream abandoned (no viewer polls for {settings.HLS_VIEWER_TIMEOUT}s): {m3u8_path}")
                        self.stop(m3u8_path)
                        return

                    if request_window is not None and file_pos >= next_window_request_at:
                        request_window(file_pos)
                        next_window_request_at = file_pos + settings.HLS_PREFETCH_BYTES // 2

                    available = get_sequential_bytes()
                    with contextlib.suppress(OSError):
                        available = min(available, os.path.getsize(filepath))
                    # Only ever stream within the mdat box; the moov tail beyond
                    # mdat_end is already in the preamble.
                    target = min(available, mdat_end)

                    if target <= file_pos:
                        now = time.monotonic()
                        # Same dropped-deadline recovery as _pipe_feeder.
                        if (
                            request_window is not None
                            and now - last_progress_time > 15
                            and now - last_stall_rerush > 15
                        ):
                            request_window(file_pos)
                            last_stall_rerush = now
                        if now - last_progress_time > settings.HLS_STALL_TIMEOUT:
                            log.debug(f"HLS remux stream stalled ({settings.HLS_STALL_TIMEOUT}s no progress): {m3u8_path}")
                            self.stop(m3u8_path)
                            return
                        time.sleep(0.5)
                        continue

                    to_read = target - file_pos
                    hit_eof = False
                    while to_read > 0:
                        data = f.read(min(to_read, PIPE_READ_CHUNK))
                        if not data:
                            hit_eof = True
                            break
                        try:
                            proc.stdin.write(data)  # type: ignore[union-attr]
                            proc.stdin.flush()  # type: ignore[union-attr]
                        except BrokenPipeError:
                            return
                        file_pos += len(data)
                        to_read -= len(data)
                        last_progress_time = time.monotonic()

                    if hit_eof:
                        time.sleep(0.5)
                        continue

                    if file_pos >= mdat_end:
                        break

        finally:
            with contextlib.suppress(Exception):
                proc.stdin.close()  # type: ignore[union-attr]


def _atomic_write(path: str, content: str) -> None:
    # Use a unique tmp file so concurrent writers can't clobber each other's
    # in-flight tmp before the rename.
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
        # mkstemp defaults to 0600; nginx workers run as www-data and need
        # read access to the playlist files served from /play/.
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


# Cache of master-playlist signatures so we don't rewrite identical content on
# every status poll (frontend polls every 1-3s per active viewer).
_master_playlist_cache: Dict[str, Tuple[str, ...]] = {}
_master_playlist_cache_lock = threading.Lock()


def clear_master_playlist_cache_under(output_dir: str) -> None:
    """Drop master-playlist cache entries rooted under `output_dir`.

    Called on torrent removal so the cache doesn't grow unbounded across the
    daemon's lifetime; entries are scoped to per-torrent output dirs that
    disappear when the torrent does.
    """
    norm = os.path.normpath(output_dir) + os.sep
    with _master_playlist_cache_lock:
        for key in [k for k in _master_playlist_cache if os.path.normpath(k).startswith(norm)]:
            _master_playlist_cache.pop(key, None)


def _read_ffmpeg_master(path: str) -> str | None:
    """Return the master playlist ffmpeg writes for a multi-audio stream, or
    ``None`` when ``path`` is a plain media playlist. Media playlists grow with
    every segment, so only the head is read; a master is a few hundred bytes."""
    with open(path) as f:
        content = f.read(16384)
    return content if "#EXT-X-STREAM-INF" in content else None


def write_hls_master_playlist(
    output_dir: str,
    video_m3u8_filename: str,
    vtt_filenames: List[str],
) -> str:
    """Generate an HLS master playlist that wraps the video media playlist and
    one subtitle media playlist per VTT file, so hls.js (and native HLS clients)
    can manage subtitle selection through EXT-X-MEDIA:TYPE=SUBTITLES tracks.

    Returns the master playlist filename.
    """
    base = os.path.splitext(video_m3u8_filename)[0]
    master_filename = f"{base}_master.m3u8"
    master_path = os.path.join(output_dir, master_filename)

    # Skip rewrite if the inputs are unchanged since last call. Frontend polls
    # the status endpoint every 1-3s; without this, the master + every subtitle
    # sub-playlist is rewritten on every poll for every viewer.
    # A multi-audio stream's "video" playlist is ffmpeg's own master listing
    # the audio renditions; merge it rather than nesting one master in another.
    ffmpeg_master = _read_ffmpeg_master(os.path.join(output_dir, video_m3u8_filename))
    signature: Tuple[str, ...] = (
        video_m3u8_filename, ffmpeg_master or "", *vtt_filenames
    )
    with _master_playlist_cache_lock:
        if _master_playlist_cache.get(master_path) == signature and os.path.isfile(master_path):
            return master_filename

    # Use a generous fixed segment duration so hls.js never tries to fetch a
    # "next" subtitle segment; the VTT's own cue timestamps determine when each
    # cue is displayed, independent of EXTINF.
    duration = 86400.0
    target_duration = int(math.ceil(duration))

    # Resolve each VTT's language to a (BCP-47 code, display name) pair, then
    # assign unique NAMEs when a language has multiple tracks. hls.js's
    # subtitleTrackMatchesTextTrack matches by label+lang, so two manifest
    # tracks sharing both end up rendered concurrently when one is selected.
    resolved: List[Tuple[str, str]] = []
    for vtt in vtt_filenames:
        vtt_stem = os.path.splitext(vtt)[0]
        raw = vtt_stem.rsplit("_", 1)[-1] if "_" in vtt_stem else ""
        code, display = _resolve_subtitle_language(raw.replace('"', ""))
        resolved.append((code, display))
    name_totals: Dict[str, int] = {}
    for _code, display in resolved:
        name_totals[display] = name_totals.get(display, 0) + 1

    lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
    name_seen: Dict[str, int] = {}
    for vtt, (lang_code, display) in zip(vtt_filenames, resolved, strict=False):
        name_seen[display] = name_seen.get(display, 0) + 1
        name = (
            f"{display} {name_seen[display]}"
            if name_totals[display] > 1
            else display
        )
        sub_playlist_filename = f"{vtt}.m3u8"
        sub_playlist_path = os.path.join(output_dir, sub_playlist_filename)
        # URI attributes in HLS manifests must be valid URIs — VTT filenames can
        # contain spaces, commas, and other chars that produce malformed manifests
        # if interpolated raw. Escape both the sub-playlist URI in the master and
        # the VTT URI inside the sub-playlist itself.
        sub_playlist_uri = urllib.parse.quote(sub_playlist_filename)
        vtt_uri = urllib.parse.quote(vtt)
        _atomic_write(
            sub_playlist_path,
            (
                "#EXTM3U\n"
                "#EXT-X-VERSION:3\n"
                "#EXT-X-PLAYLIST-TYPE:VOD\n"
                f"#EXT-X-TARGETDURATION:{target_duration}\n"
                "#EXT-X-MEDIA-SEQUENCE:0\n"
                f"#EXTINF:{duration:.3f},\n"
                f"{vtt_uri}\n"
                "#EXT-X-ENDLIST\n"
            ),
        )
        # Only emit LANGUAGE for a determined language; an empty LANGUAGE=""
        # is invalid and makes Safari fall back to "Unknown".
        language_attr = f'LANGUAGE="{lang_code}",' if lang_code else ""
        lines.append(
            f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="{name}",'
            + f"{language_attr}DEFAULT=NO,AUTOSELECT=YES,FORCED=NO,"
            + f'URI="{sub_playlist_uri}"'
        )

    stream_inf = "#EXT-X-STREAM-INF:BANDWIDTH=2000000"
    stream_uri = video_m3u8_filename
    if ffmpeg_master:
        # Carry ffmpeg's audio renditions and its variant line over as-is,
        # escaping the URIs it writes raw.
        master_lines = ffmpeg_master.splitlines()
        for i, line in enumerate(master_lines):
            if line.startswith("#EXT-X-MEDIA:"):
                lines.append(re.sub(r'URI="([^"]*)"', lambda m: f'URI="{urllib.parse.quote(m.group(1))}"', line))
            elif line.startswith("#EXT-X-STREAM-INF:") and i + 1 < len(master_lines):
                stream_inf, stream_uri = line, master_lines[i + 1]
    if vtt_filenames:
        stream_inf += ',SUBTITLES="subs"'
    lines.append(stream_inf)
    lines.append(urllib.parse.quote(stream_uri))

    _atomic_write(master_path, "\n".join(lines) + "\n")
    with _master_playlist_cache_lock:
        _master_playlist_cache[master_path] = signature
    return master_filename
