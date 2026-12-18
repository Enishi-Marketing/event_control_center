import hashlib
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from threading import Event

from PIL import Image

from services.file_publication import publish_new_file
from services.hash_service import HashService
from services.metadata_service import MetadataService
from services.photo_brightness import brighten
from services.social_video_service import SocialVideoProgress, SocialVideoService


PHOTO_EXTENSIONS = {
    ".cr3",
    ".cr2",
    ".dng",
    ".nef",
    ".arw",
    ".raf",
    ".orf",
    ".rw2",
    ".raw",
    ".jpg",
    ".jpeg",
    ".heic",
    ".heif",
    ".png",
    ".webp",
    ".tif",
    ".tiff",
    ".gif",
    ".bmp",
    ".avif",
    ".psd",
    ".psb",
    ".srw",
    ".pef",
    ".nrw",
    ".crw",
    ".sr2",
    ".srf",
    ".erf",
    ".3fr",
    ".fff",
    ".iiq",
    ".rwl",
    ".x3f",
}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mxf", ".avi", ".mts", ".m2ts", ".m4v", ".mkv", ".webm", ".3gp", ".mpeg", ".mpg", ".wmv"}
THUMBNAIL_SIZE = 160


def is_system_file(path: Path) -> bool:
    """Known OS and camera bookkeeping is neither media nor a cleanup blocker.

    Match specific sidecars, not entire directories or arbitrary non-media
    extensions, so unexpected files still receive the source-safety checks.
    """
    name = path.name.casefold()
    parent = path.parent.name.casefold()
    return (
        name == ".ds_store"
        or name.startswith("._")
        or re.fullmatch(r"nikon[0-9]+\.dsc", name) is not None
        or (parent == "canonmsc" and re.fullmatch(r"m[0-9]+\.ctg", name) is not None)
        or (parent == "ncfl" and name == "ncsorlst.lst")
        or (parent == ".fseventsd" and name == "fseventsd-uuid")
    )


@dataclass(frozen=True)
class MediaThumbnail:
    """A small preview image generated for a scanned media file."""

    source: Path
    path: Path


@dataclass(frozen=True)
class MediaFile:
    """A supported media file discovered during a source scan."""

    path: Path
    media_type: str
    capture_time: datetime
    size: int


@dataclass(frozen=True)
class MediaSession:
    """A group of media files captured close together in time."""

    index: int
    files: tuple[MediaFile, ...]
    start_thumbnail: MediaThumbnail | None = None
    end_thumbnail: MediaThumbnail | None = None

    @property
    def start_time(self) -> datetime:
        return self.files[0].capture_time

    @property
    def end_time(self) -> datetime:
        return self.files[-1].capture_time

    @property
    def photo_count(self) -> int:
        return sum(1 for item in self.files if item.media_type == "photo")

    @property
    def video_count(self) -> int:
        return sum(1 for item in self.files if item.media_type == "video")

    @property
    def photos(self) -> tuple[MediaFile, ...]:
        return tuple(item for item in self.files if item.media_type == "photo")


@dataclass(frozen=True)
class MediaScanResult:
    """The result of scanning an import source."""

    source: Path
    files: tuple[MediaFile, ...]
    sessions: tuple[MediaSession, ...]
    skipped_count: int = 0
    failures: tuple[str, ...] = ()
    thumbnail_failures: tuple[str, ...] = ()
    other_files: tuple[Path, ...] = ()

    @property
    def photo_count(self) -> int:
        return sum(1 for item in self.files if item.media_type == "photo")

    @property
    def video_count(self) -> int:
        return sum(1 for item in self.files if item.media_type == "video")

    @property
    def start_time(self) -> datetime | None:
        return self.files[0].capture_time if self.files else None

    @property
    def end_time(self) -> datetime | None:
        return self.files[-1].capture_time if self.files else None


@dataclass
class ImportProgress:
    """Progress details emitted while importing media."""

    current: int
    total: int
    current_file: Path | None = None
    message: str = ""
    current_bytes: int = 0
    total_bytes: int = 0
    bytes_per_second: float = 0.0
    phase: str = ""
    encoded_seconds: float = 0.0
    duration_seconds: float | None = None


@dataclass
class ImportedFile:
    """An original whose source and archive copy matched during import."""

    source: Path
    destination: Path
    media_type: str
    capture_time: datetime | None = None


@dataclass
class ImportSummary:
    """Final import outcome."""

    photos_imported: int = 0
    videos_imported: int = 0
    skipped: int = 0
    failed: int = 0
    cancelled: bool = False
    social_videos_generated: int = 0
    social_videos_failed: int = 0
    imported_sources: list[Path] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    imported_files: list[ImportedFile] = field(default_factory=list)
    check: dict[str, object] | None = None

    @property
    def imported_photos(self) -> list[Path]:
        return [item.destination for item in self.imported_files if item.media_type == "photo"]


class ImportService:
    """Scans, groups, copies, verifies, and logs event media imports."""

    def __init__(
        self,
        hash_service: HashService | None = None,
        metadata_service: MetadataService | None = None,
    ) -> None:
        self.hash_service = hash_service or HashService()
        self.metadata_service = metadata_service or MetadataService()

    def scan_media(self, source: Path, session_gap_minutes: int, *, reprocess: bool = False) -> MediaScanResult:
        failures: list[str] = []
        thumbnail_failures: list[str] = []
        files: list[MediaFile] = []
        skipped_count = 0
        other_files: list[Path] = []

        if not source.exists() or not source.is_dir():
            raise FileNotFoundError(f"Source folder is not available: {source}")

        for path in self._walk_source(source, failures, reprocess=reprocess):
            media_type = self._media_type(path)
            if media_type is None:
                skipped_count += 1
                if not is_system_file(path):
                    other_files.append(path)
                continue
            if reprocess and path.is_symlink():
                failures.append(f"{path}: linked media cannot be moved into the event")
                continue

            media_file = self._build_media_file(path, media_type, failures)
            if media_file is not None:
                files.append(media_file)

        files.sort(key=lambda item: (item.capture_time, str(item.path).casefold()))
        sessions = self.detect_sessions(files, session_gap_minutes)
        sessions = self._with_session_thumbnails(sessions, thumbnail_failures)
        return MediaScanResult(
            source=source,
            files=tuple(files),
            sessions=tuple(sessions),
            skipped_count=skipped_count,
            failures=tuple(failures),
            thumbnail_failures=tuple(thumbnail_failures),
            other_files=tuple(other_files),
        )

    def detect_sessions(
        self,
        files: list[MediaFile],
        session_gap_minutes: int,
    ) -> list[MediaSession]:
        if not files:
            return []

        sessions: list[MediaSession] = []
        current: list[MediaFile] = [files[0]]
        gap_seconds = max(1, session_gap_minutes) * 60

        for media_file in files[1:]:
            gap = (media_file.capture_time - current[-1].capture_time).total_seconds()
            if gap > gap_seconds:
                sessions.append(MediaSession(len(sessions) + 1, tuple(current)))
                current = []
            current.append(media_file)

        sessions.append(MediaSession(len(sessions) + 1, tuple(current)))
        return sessions

    def files_in_time_range(
        self,
        files: tuple[MediaFile, ...],
        start_time: datetime,
        end_time: datetime,
    ) -> list[MediaFile]:
        return [
            item
            for item in files
            if start_time <= item.capture_time <= end_time
        ]

    def import_media(
        self,
        files: list[MediaFile],
        event_folder: Path,
        source: Path,
        cancel_event: Event,
        progress_callback: Callable[[ImportProgress], None] | None = None,
        skipped_count: int = 0,
        event_name: str | None = None,
        *,
        reprocess: bool = False,
    ) -> ImportSummary:
        summary = ImportSummary(skipped=skipped_count)
        total = len(files)
        base_name = self._safe_filename(
            event_name or self._event_name_from_folder(event_folder)
        )
        photo_sequence = self._next_sequence(
            event_folder / "Raw" / "Photos",
            base_name,
        )
        video_sequence = self._next_sequence(
            event_folder / "Raw" / "Videos",
            f"{base_name} clip",
        )
        retained_names: set[tuple[str, str]] = set()

        for index, media_file in enumerate(files, start=1):
            if cancel_event.is_set():
                summary.cancelled = True
                summary.skipped += total - index + 1
                break

            self._emit_progress(
                progress_callback,
                index,
                total,
                media_file.path,
                current_bytes=0,
                total_bytes=media_file.size,
                phase="Organizing originals" if reprocess else "Copying",
            )
            is_photo = media_file.media_type == "photo"
            prefix = base_name if is_photo else f"{base_name} clip"
            archive_folder = event_folder / "Raw" / ("Photos" if is_photo else "Videos")
            name_key = (media_file.media_type, media_file.path.stem.casefold())
            keep_existing = (
                reprocess and media_file.path.parent == archive_folder
                and name_key not in retained_names
                and re.fullmatch(rf"{re.escape(prefix)} \d{{3,}}(?:_\d+)?", media_file.path.stem) is not None
            )
            destination_name = media_file.path.name if keep_existing else self._renamed_media_name(
                prefix, photo_sequence if is_photo else video_sequence, media_file.path.suffix,
            )
            if not keep_existing:
                if is_photo:
                    photo_sequence += 1
                else:
                    video_sequence += 1

            try:
                if reprocess:
                    destination = self._relocate_and_verify(
                        media_file, event_folder, destination_name, keep_existing,
                        index, total, progress_callback,
                    )
                else:
                    destination = self._copy_and_verify(
                        media_file, event_folder, destination_name, index, total, progress_callback,
                    )
            except Exception as exc:
                summary.failed += 1
                summary.failures.append(f"{media_file.path}: {exc}")
                continue

            if destination is None:
                summary.failed += 1
                summary.failures.append(f"{media_file.path}: hash verification failed")
                continue
            if keep_existing:
                retained_names.add(name_key)

            if media_file.media_type == "photo":
                summary.photos_imported += 1
            else:
                summary.videos_imported += 1
            summary.imported_sources.append(media_file.path)
            summary.imported_files.append(ImportedFile(media_file.path, destination, media_file.media_type, media_file.capture_time))

        metadata_path = event_folder / "Data" / "metadata.json"
        if metadata_path.exists() and not reprocess:
            self.metadata_service.update_import_counts(
                metadata_path,
                summary.photos_imported,
                summary.videos_imported,
            )

        self._emit_progress(
            progress_callback, len(summary.imported_files) + summary.failed, total, None,
            "Original media transfer finished.", phase="Originals transferred",
        )
        imported_videos = [item.destination for item in summary.imported_files if item.media_type == "video"]
        if imported_videos and not cancel_event.is_set():
            def video_progress(progress: SocialVideoProgress) -> None:
                if progress_callback is not None:
                    progress_callback(ImportProgress(
                        progress.current, progress.total, progress.current_file, progress.message,
                        phase="Creating smaller video", encoded_seconds=progress.encoded_seconds,
                        duration_seconds=progress.duration_seconds,
                    ))

            videos = SocialVideoService().generate_for_event(
                event_folder, regenerate_all=reprocess, cancel_event=cancel_event,
                progress_callback=video_progress if progress_callback else None,
                videos=imported_videos,
            )
            summary.social_videos_generated = videos.generated
            summary.social_videos_failed = videos.failed
            summary.cancelled = summary.cancelled or videos.cancelled
            summary.failures.extend(f"Smaller video copy for {failure}" for failure in videos.failures)
        if cancel_event.is_set():
            summary.cancelled = True

        self.write_import_log(event_folder, source, summary)
        return summary

    def write_import_log(
        self,
        event_folder: Path,
        source: Path,
        summary: ImportSummary,
    ) -> None:
        log_path = event_folder / "Data" / "import.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        lines = [
            "==================================",
            timestamp,
            "Source:",
            str(source),
            "Destination:",
            event_folder.name,
            "Photos Imported:",
            str(summary.photos_imported),
            "Videos Imported:",
            str(summary.videos_imported),
            "Smaller Videos Generated:",
            str(summary.social_videos_generated),
            "Smaller Video Failures:",
            str(summary.social_videos_failed),
            "Skipped:",
            str(summary.skipped),
            "Failures:",
            str(summary.failed),
            "Cancelled:",
            str(summary.cancelled),
        ]

        if summary.failures:
            lines.append("Failure Details:")
            lines.extend(summary.failures)

        with log_path.open("a", encoding="utf-8") as file:
            file.write("\n".join(lines) + "\n\n")

    def _walk_source(self, source: Path, failures: list[str], *, media_only: bool = False,
                     reprocess: bool = False) -> list[Path]:
        found: list[Path] = []
        for folder, directories, filenames in os.walk(
            source, onerror=lambda exc: failures.append(str(exc)), followlinks=False
        ):
            # macOS protects the volume's Trash even when camera folders are readable.
            if (
                ".Trashes" in directories
                and Path(folder) == source
                and platform.system() == "Darwin"
                and source.is_mount()
            ):
                directories.remove(".Trashes")
            for name in directories:
                path = Path(folder) / name
                if path.is_symlink():
                    failures.append(f"{path}: linked folder was not scanned")
            if reprocess:
                directories[:] = [
                    name for name in directories
                    if not self._is_event_output(Path(folder) / name, source)
                ]
            for name in filenames:
                path = Path(folder) / name
                is_media = self._media_type(path) is not None
                if is_system_file(path) or (media_only and not is_media):
                    continue
                try:
                    if path.is_file():
                        found.append(path)
                    elif is_media:
                        failures.append(f"{path}: not a readable regular file")
                except OSError as exc:
                    if is_media:
                        failures.append(f"{path}: {exc}")
        return found

    @staticmethod
    def _is_event_output(path: Path, event_folder: Path) -> bool:
        """Do not promote ECC conversions or editing-project contents to originals."""
        parts = tuple(part.casefold() for part in path.relative_to(event_folder).parts)
        if parts in {("unedited jpgs", "photos"), ("smaller videos",),
                     ("social videos",), ("raw", "smaller videos")}:
            return True
        if len(parts) != 1:
            return False
        return any((path / f"{path.name}{suffix}").is_file()
                   for suffix in (".lrcat", ".prproj", ".fcproj"))

    def _build_media_file(
        self,
        path: Path,
        media_type: str,
        failures: list[str],
    ) -> MediaFile | None:
        try:
            stat = path.stat()
        except OSError as exc:
            failures.append(f"{path}: {exc}")
            return None

        return MediaFile(
            path=path,
            media_type=media_type,
            capture_time=datetime.fromtimestamp(stat.st_mtime).astimezone(),
            size=stat.st_size,
        )

    def _media_type(self, path: Path) -> str | None:
        if is_system_file(path):
            return None
        suffix = path.suffix.casefold()
        if suffix in PHOTO_EXTENSIONS:
            return "photo"
        if suffix in VIDEO_EXTENSIONS:
            return "video"
        return None

    def _with_session_thumbnails(
        self,
        sessions: list[MediaSession],
        thumbnail_failures: list[str],
    ) -> list[MediaSession]:
        updated: list[MediaSession] = []
        for session in sessions:
            photos = session.photos
            if not photos:
                updated.append(session)
                continue

            start_thumbnail = self._build_thumbnail(photos[0], thumbnail_failures)
            end_thumbnail = (
                start_thumbnail
                if photos[-1].path == photos[0].path
                else self._build_thumbnail(photos[-1], thumbnail_failures)
            )
            updated.append(
                MediaSession(
                    index=session.index,
                    files=session.files,
                    start_thumbnail=start_thumbnail,
                    end_thumbnail=end_thumbnail,
                )
            )
        return updated

    def _build_thumbnail(
        self,
        media_file: MediaFile,
        thumbnail_failures: list[str],
    ) -> MediaThumbnail | None:
        cache_path = self._thumbnail_cache_path(media_file.path)
        if cache_path.exists():
            return MediaThumbnail(source=media_file.path, path=cache_path)

        cache_path.parent.mkdir(parents=True, exist_ok=True)
        converters = [
            [
                "sips",
                "-s",
                "format",
                "png",
                "-Z",
                str(THUMBNAIL_SIZE),
                str(media_file.path),
                "--out",
                str(cache_path),
            ],
            [
                "magick",
                str(media_file.path),
                "-auto-orient",
                "-thumbnail",
                f"{THUMBNAIL_SIZE}x{THUMBNAIL_SIZE}",
                str(cache_path),
            ],
        ]

        for command in converters:
            if shutil.which(command[0]) is None:
                continue
            try:
                completed = subprocess.run(
                    command,
                    check=False,
                    capture_output=True,
                    timeout=20,
                    text=True,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                thumbnail_failures.append(f"Thumbnail {media_file.path}: {exc}")
                continue

            if completed.returncode == 0 and cache_path.exists():
                try:
                    with Image.open(cache_path) as image:
                        adjusted = brighten(image)
                        if adjusted is not image:
                            adjusted.save(cache_path, format="PNG")
                    return MediaThumbnail(source=media_file.path, path=cache_path)
                except Exception as exc:
                    cache_path.unlink(missing_ok=True)
                    thumbnail_failures.append(f"Thumbnail {media_file.path}: {exc}")

        cache_path.unlink(missing_ok=True)
        thumbnail_failures.append(
            f"Thumbnail {media_file.path}: preview could not be generated"
        )
        return None

    def _thumbnail_cache_path(self, source: Path) -> Path:
        try:
            stat = source.stat()
            fingerprint = f"brightness-v1|{source}|{stat.st_mtime_ns}|{stat.st_size}"
        except OSError:
            fingerprint = str(source)
        digest = hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()
        return (
            Path(tempfile.gettempdir())
            / "event_control_center_thumbnails"
            / f"{digest}.png"
        )

    def _copy_and_verify(
        self,
        media_file: MediaFile,
        event_folder: Path,
        destination_name: str,
        current: int,
        total: int,
        progress_callback: Callable[[ImportProgress], None] | None,
    ) -> Path | None:
        folder = event_folder / "Raw" / (
            "Photos" if media_file.media_type == "photo" else "Videos"
        )
        folder.mkdir(parents=True, exist_ok=True)
        destination = self._unique_destination(folder / destination_name)

        try:
            self._copy_with_progress(
                media_file, destination, current, total, progress_callback,
            )
            self._emit_progress(
                progress_callback,
                current,
                total,
                media_file.path,
                current_bytes=media_file.size,
                total_bytes=media_file.size,
                phase="Verifying",
            )
            if self.hash_service.verify(media_file.path, destination):
                return destination
            destination.unlink(missing_ok=True)
            return None
        except Exception:
            destination.unlink(missing_ok=True)
            raise

    def _relocate_and_verify(
        self, media_file: MediaFile, event_folder: Path, destination_name: str,
        keep_existing: bool, current: int, total: int,
        progress_callback: Callable[[ImportProgress], None] | None,
    ) -> Path:
        """Move an original atomically within the event and verify its contents."""
        source = media_file.path
        folder = event_folder / "Raw" / (
            "Photos" if media_file.media_type == "photo" else "Videos"
        )
        if source.resolve() != source or not source.is_relative_to(event_folder):
            raise ValueError("The original must be a regular file inside this event.")
        folder.mkdir(parents=True, exist_ok=True)
        if folder.resolve() != folder:
            raise ValueError(f"Cannot organize into a linked folder: {folder}")
        original_stat = source.stat()
        if original_stat.st_size != media_file.size:
            raise ValueError("The original changed since scanning. Scan again.")
        self._emit_progress(
            progress_callback, current, total, source, phase="Verifying original",
            current_bytes=0, total_bytes=media_file.size,
        )
        digest = self.hash_service.sha256(source)
        verified_stat = source.stat()
        if (verified_stat.st_mtime_ns != original_stat.st_mtime_ns
            or verified_stat.st_size != original_stat.st_size
            or verified_stat.st_ino != original_stat.st_ino):
            raise ValueError("The original changed during verification. Scan again.")

        # Retain existing standard names when retrying an interrupted reprocess.
        if keep_existing:
            return source

        destination = self._unique_destination(folder / destination_name)
        if not publish_new_file(source, destination):
            raise FileExistsError(f"Original destination already exists: {destination}")
        try:
            if self.hash_service.sha256(destination) != digest:
                raise ValueError("hash verification failed")
        except Exception as exc:
            try:
                if not publish_new_file(destination, source):
                    raise FileExistsError(source)
            except OSError as rollback:
                raise ValueError(f"{exc}; original retained at {destination}: {rollback}") from exc
            raise
        # Only prune directories emptied by this move; retain sidecars and other files.
        parent = source.parent
        protected = {event_folder, event_folder / "Raw", event_folder / "Data", event_folder / "Finals",
                     event_folder / "Raw" / "Photos", event_folder / "Raw" / "Videos"}
        while parent not in protected:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
        return destination

    def _copy_with_progress(
        self,
        media_file: MediaFile,
        destination: Path,
        current: int,
        total: int,
        progress_callback: Callable[[ImportProgress], None] | None,
    ) -> None:
        total_bytes = media_file.size
        copied = 0
        started_at = time.monotonic()
        last_emit_at = started_at
        chunk_size = 1024 * 1024 * 4

        with (
            media_file.path.open("rb") as source_file,
            destination.open("wb") as dest_file,
        ):
            while True:
                chunk = source_file.read(chunk_size)
                if not chunk:
                    break

                dest_file.write(chunk)
                copied += len(chunk)
                now = time.monotonic()
                if now - last_emit_at >= 0.1 or copied >= total_bytes:
                    elapsed = max(now - started_at, 0.001)
                    self._emit_progress(
                        progress_callback,
                        current,
                        total,
                        media_file.path,
                        current_bytes=copied,
                        total_bytes=total_bytes,
                        bytes_per_second=copied / elapsed,
                        phase="Copying",
                    )
                    last_emit_at = now

        shutil.copystat(media_file.path, destination, follow_symlinks=True)

    def _unique_destination(self, destination: Path) -> Path:
        if not destination.exists():
            return destination

        stem = destination.stem
        suffix = destination.suffix
        for number in range(1, 1000):
            candidate = destination.with_name(f"{stem}_{number:03d}{suffix}")
            if not candidate.exists():
                return candidate

        raise FileExistsError(f"No available filename for {destination.name}")

    def _event_name_from_folder(self, event_folder: Path) -> str:
        folder_name = event_folder.name
        if " - " in folder_name:
            return folder_name.split(" - ", 1)[1]
        return folder_name

    def _safe_filename(self, name: str) -> str:
        cleaned = re.sub(r'[\\/:*?"<>|]+', "-", name.strip())
        cleaned = re.sub(r"\s+", " ", cleaned)
        return cleaned.strip(" .") or "Event"

    def _renamed_media_name(self, prefix: str, sequence: int, suffix: str) -> str:
        return f"{prefix} {sequence:03d}{suffix}"

    def _next_sequence(self, folder: Path, prefix: str) -> int:
        if not folder.exists():
            return 1

        pattern = re.compile(rf"^{re.escape(prefix)} (?P<number>\d{{3,}})(?:_|$)")
        highest = 0
        for path in folder.iterdir():
            if not path.is_file():
                continue
            match = pattern.match(path.stem)
            if match is not None:
                highest = max(highest, int(match.group("number")))

        return highest + 1

    def _emit_progress(
        self,
        progress_callback: Callable[[ImportProgress], None] | None,
        current: int,
        total: int,
        current_file: Path | None,
        message: str = "",
        current_bytes: int = 0,
        total_bytes: int = 0,
        bytes_per_second: float = 0.0,
        phase: str = "",
    ) -> None:
        if progress_callback is not None:
            progress_callback(
                ImportProgress(
                    current,
                    total,
                    current_file,
                    message,
                    current_bytes,
                    total_bytes,
                    bytes_per_second,
                    phase,
                )
            )


class Importer(ImportService):
    """Backward-compatible alias for the media import service."""
