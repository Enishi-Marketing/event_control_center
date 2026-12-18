"""Create compressed staff download copies while preserving event originals."""

import os
import re
import shutil
import subprocess
import tempfile
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event

from imageio_ffmpeg import get_ffmpeg_exe

from services.file_publication import publish_new_file
from services.media_identity import media_identity, same_content
from services.video_proxy_validation import record_proxy


SMALLER_VIDEO_FOLDER = Path("Raw") / "Smaller Videos"
VIDEO_BITRATE_LIMIT = "5M"
AUDIO_BITRATE = "128k"
# The filter is an identity operation for 1080p and smaller clips. FFmpeg
# preserves the display matrix without baking in rotation; players (including
# FilmCraft's decoder) apply it, so both originals and proxies stay aligned.
DOWNLOAD_SCALE = (
    "scale=w='if(gte(iw,ih),min(iw,1920),min(iw,1080))':"
    "h='if(gte(iw,ih),min(ih,1080),min(ih,1920))':"
    "force_original_aspect_ratio=decrease:force_divisible_by=2"
)


@dataclass(frozen=True)
class SocialVideoProgress:
    current: int
    total: int
    current_file: Path | None = None
    message: str = ""
    encoded_seconds: float = 0.0
    duration_seconds: float | None = None


@dataclass
class SocialVideoSummary:
    generated: int = 0
    skipped: int = 0
    failed: int = 0
    cancelled: bool = False
    source_bytes: int = 0
    output_bytes: int = 0
    failures: list[str] = field(default_factory=list)


class SocialVideoService:
    """Export H.264/AAC MP4s at up to 1080p with a 5 Mbps video ceiling."""

    @staticmethod
    def prepare_folder(event_folder: Path) -> Path:
        """Move earlier top-level copies under Raw without overwriting."""
        destination = event_folder / SMALLER_VIDEO_FOLDER
        destination.parent.mkdir(parents=True, exist_ok=True)
        for legacy in (event_folder / "Smaller Videos", event_folder / "Social Videos"):
            if legacy.is_dir() and not destination.exists():
                legacy.rename(destination)
        destination.mkdir(parents=True, exist_ok=True)
        return destination

    def generate_for_event(
        self, event_folder: Path, regenerate_all: bool = False,
        cancel_event: Event | None = None,
        progress_callback: Callable[[SocialVideoProgress], None] | None = None,
        *,
        videos: Sequence[Path] | None = None,
    ) -> SocialVideoSummary:
        # Import here to share the scanner's extension set without a module cycle.
        from services.importer import VIDEO_EXTENSIONS, is_system_file

        if not (event_folder / "Raw").is_dir():
            raise ValueError("Choose an event folder containing its Raw folder.")
        if videos is None:
            self.prepare_folder(event_folder)
            sources = sorted(
                (path for path in (event_folder / "Raw" / "Videos").rglob("*")
                 if path.is_file() and not is_system_file(path) and path.suffix.casefold() in VIDEO_EXTENSIONS),
                key=lambda path: str(path).casefold(),
            )
        else:
            sources = list(videos)
        summary = SocialVideoSummary()
        for index, source in enumerate(sources, start=1):
            if cancel_event is not None and cancel_event.is_set():
                summary.cancelled = True
                break
            def report(encoded: float = 0.0, duration: float | None = None) -> None:
                if progress_callback is not None:
                    progress_callback(SocialVideoProgress(
                        index, len(sources), source, "Compressing archived video…", encoded, duration,
                    ))

            report()
            try:
                if self.create_copy(
                    source, event_folder, regenerate_all,
                    progress_callback=report if progress_callback else None,
                ):
                    summary.generated += 1
                    summary.source_bytes += source.stat().st_size
                    summary.output_bytes += self.destination_for(source, event_folder).stat().st_size
                else:
                    summary.skipped += 1
            except Exception as exc:
                summary.failed += 1
                summary.failures.append(f"{source.name}: {exc}")
        if progress_callback:
            completed = summary.generated + summary.skipped + summary.failed
            progress_callback(SocialVideoProgress(completed, len(sources), message="Video compression finished."))
        return summary

    @staticmethod
    def destination_for(source: Path, event_folder: Path) -> Path:
        """Preserve subfolders and distinguish equal stems with different formats."""
        raw = event_folder / "Raw" / "Videos"
        relative = source.relative_to(raw) if source.is_relative_to(raw) else Path(source.name)
        # Include the original extension to avoid camera.mov/camera.mp4 collisions.
        name = f"{relative.name}.mp4" if relative.suffix.casefold() != ".mp4" else relative.name
        return event_folder / SMALLER_VIDEO_FOLDER / relative.parent / name

    def create_copy(
        self, source: Path, event_folder: Path, replace_existing: bool = False,
        *, progress_callback: Callable[[float, float | None], None] | None = None,
    ) -> bool:
        """Publish a complete compressed copy atomically, preserving originals."""
        self.prepare_folder(event_folder)
        destination = self.destination_for(source, event_folder)
        if destination.exists() and not replace_existing:
            return False
        destination_folder = destination.parent
        destination_folder.mkdir(parents=True, exist_ok=True)
        original_identity = media_identity(source)

        with tempfile.TemporaryDirectory(prefix=".social-video-", dir=destination_folder) as workdir:
            staged = Path(workdir) / "output.mp4"
            command = [get_ffmpeg_exe(), "-hide_banner", "-loglevel",
                       "info" if progress_callback else "error", "-nostdin"]
            if progress_callback:
                command += ["-nostats", "-stats_period", "0.5", "-progress", "pipe:1"]
            command += [
                "-noautorotate", "-i", str(source), "-map", "0:v:0", "-map", "0:a?",
                "-vf", DOWNLOAD_SCALE, "-c:v", "libx264", "-preset", "medium",
                "-crf", "23", "-maxrate", VIDEO_BITRATE_LIMIT, "-bufsize", "10M",
                "-pix_fmt", "yuv420p", "-fps_mode", "passthrough", "-c:a", "aac", "-b:a", AUDIO_BITRATE,
                "-movflags", "+faststart", "-map_metadata", "-1", str(staged),
            ]
            if progress_callback:
                returncode, detail = self._encode_with_progress(command, progress_callback)
            else:
                completed = subprocess.run(command, capture_output=True, text=True)
                returncode = completed.returncode
                detail = (completed.stderr or completed.stdout or "").strip()
            if returncode:
                raise RuntimeError(detail or "The encoder could not compress this video.")
            if not staged.is_file() or staged.stat().st_size == 0:
                raise RuntimeError("The video converter did not produce a complete MP4.")
            if not same_content(original_identity, media_identity(source)):
                raise RuntimeError("The original video changed during compression; no smaller copy was published.")
            shutil.copystat(source, staged)
            proxy_identity = media_identity(staged)
            if replace_existing:
                os.replace(staged, destination)
            elif not publish_new_file(staged, destination):
                return False
            record_proxy(event_folder, source, destination, original_identity, proxy_identity)
        return True

    @staticmethod
    def _encode_with_progress(
        command: list[str], progress_callback: Callable[[float, float | None], None],
    ) -> tuple[int, str]:
        """Read FFmpeg's time-based progress and input duration without another probe."""
        diagnostics: deque[str] = deque(maxlen=30)
        duration: float | None = None
        encoded = 0.0
        with subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
        ) as process:
            try:
                assert process.stdout is not None
                for line in process.stdout:
                    line = line.strip()
                    match = re.search(r"\bDuration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", line)
                    if match and duration is None:
                        hours, minutes, seconds = match.groups()
                        duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
                        progress_callback(encoded, duration)
                    if line.startswith("out_time_us="):
                        try:
                            encoded = max(encoded, int(line.split("=", 1)[1]) / 1_000_000)
                        except ValueError:
                            pass  # Some encoders initially report N/A.
                    elif line.startswith("progress="):
                        progress_callback(encoded, duration)
                    elif line and not re.match(r"^\w+=", line):
                        diagnostics.append(line)
                return process.wait(), "\n".join(diagnostics)
            except BaseException:
                if process.poll() is None:
                    process.kill()
                raise
