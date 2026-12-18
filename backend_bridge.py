"""JSON command bridge used by the native SwiftUI macOS interface.

The bridge deliberately owns no business rules.  It adapts the existing Python
services to a small, stable command interface so the desktop UI can evolve
without duplicating media, folder, metadata, or configuration logic in Swift.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from threading import Event
from typing import Any, Callable

from config.config import AppConfig
from services.archive_service import ArchiveService
from services.drive_detector import DriveDetector
from services.event_reprocess_service import EventReprocessService
from services.folder_service import FolderService
from services.filmcraft_service import FilmcraftProgress, FilmcraftService, FilmcraftSummary
from services.hero_library_service import HeroLibraryService
from services.importer import ImportProgress, ImportService, MediaFile, MediaScanResult
from services.import_check_service import ImportCheckService
from services.keyword_service import KeywordVocabulary
from services.media_count_service import MediaCountService
from services.metadata_service import MetadataService
from services.project_service import ProjectService
from services.search_service import MetadataSearchRecord, MetadataSearchService
from services.source_cleanup_service import SourceCleanupProgress, SourceCleanupService
from services.social_video_service import SocialVideoProgress, SocialVideoService
from services.sync_service import SyncService
from services.unedited_jpg_service import UneditedJpgProgress, UneditedJpgService


def _config() -> dict[str, str]:
    return {
        "default_event_year": AppConfig.DEFAULT_EVENT_YEAR,
        "default_school_year": AppConfig.DEFAULT_SCHOOL_YEAR,
        "event_root": str(AppConfig.EVENT_ROOT) if AppConfig.SHARED_DRIVE_CONFIGURED else "",
        "local_event_root": str(AppConfig.LOCAL_EVENT_ROOT),
        "multimedia_events_root": str(AppConfig.MULTIMEDIA_EVENTS_ROOT) if AppConfig.SHARED_DRIVE_CONFIGURED else "",
        "local_events_root": str(AppConfig.LOCAL_EVENTS_ROOT),
        "google_sheets_credentials_file": AppConfig.GOOGLE_SHEETS_CREDENTIALS_FILE,
        "google_sheets_spreadsheet_id": AppConfig.GOOGLE_SHEETS_SPREADSHEET_ID,
        "google_sheets_worksheet_name": AppConfig.GOOGLE_SHEETS_WORKSHEET_NAME,
        "lightroom_template_dir": AppConfig.LIGHTROOM_TEMPLATE_OVERRIDE,
        "premiere_template": AppConfig.PREMIERE_TEMPLATE_OVERRIDE,
        "hero_source_roots": AppConfig.HERO_SOURCE_ROOTS,
        "hero_workspace_root": str(AppConfig.HERO_WORKSPACE_ROOT),
        "hero_publish_root": str(AppConfig.HERO_PUBLISH_ROOT),
    }


def _search_roots(source: str) -> dict[str, Path]:
    drive_roots = AppConfig.SHARED_DRIVE_CONFIGURED
    if source == "Current year":
        roots = {"Local Events": AppConfig.LOCAL_EVENT_ROOT}
        if drive_roots:
            roots["Google Drive"] = AppConfig.EVENT_ROOT
        return roots
    if source == "Google Drive":
        return {"Google Drive": AppConfig.ARCHIVE_DRIVE_ROOT} if drive_roots else {}
    if source == "Local Events":
        return {"Local Events": AppConfig.ARCHIVE_SOURCE_ROOT}
    roots = {"Local Events": AppConfig.ARCHIVE_SOURCE_ROOT}
    if drive_roots:
        roots["Google Drive"] = AppConfig.ARCHIVE_DRIVE_ROOT
    return roots


def _record(record: MetadataSearchRecord) -> dict[str, Any]:
    return {
        "event_folder": str(record.event_folder),
        "source_name": record.source_name,
        "event_name": record.event_name,
        "date": record.date,
        "school_year": record.school_year,
        "grades": record.grades,
        "keywords": record.keywords,
        "description": record.description,
        "photo_count": record.photo_count,
        "video_count": record.video_count,
        "unedited_jpg_count": record.unedited_jpg_count,
        "last_modified": record.last_modified,
    }


def _scan_result(result: MediaScanResult) -> dict[str, Any]:
    return {
        "source": str(result.source),
        "photo_count": result.photo_count,
        "video_count": result.video_count,
        "skipped_count": result.skipped_count,
        "other_files": [str(path) for path in result.other_files],
        "failures": list(result.failures),
        "sessions": [
            {
                "index": session.index,
                "start_time": session.start_time.isoformat(),
                "end_time": session.end_time.isoformat(),
                "photo_count": session.photo_count,
                "video_count": session.video_count,
                "file_count": len(session.files),
                "file_paths": [str(item.path) for item in session.files],
                "start_thumbnail": (
                    str(session.start_thumbnail.path)
                    if session.start_thumbnail is not None
                    else None
                ),
                "end_thumbnail": (
                    str(session.end_thumbnail.path)
                    if session.end_thumbnail is not None
                    else None
                ),
            }
            for session in result.sessions
        ],
    }


def _available_sources(_payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "sources": [
            {
                "name": source.name,
                "path": str(source.path),
                "is_removable": source.is_removable,
                "priority": source.priority,
            }
            for source in DriveDetector().available_sources()
        ]
    }


def _import_drive_settings(_payload: dict[str, Any]) -> dict[str, Any]:
    drives = {
        source.drive_id: {
            "id": source.drive_id,
            "name": source.name,
            "path": str(source.path),
            "priority": source.priority,
        }
        for source in DriveDetector().detected_drives()
    }
    for drive_id, preference in AppConfig.IMPORT_DRIVE_PREFERENCES.items():
        drives.setdefault(drive_id, {"id": drive_id, "path": None, **preference})
    return {"drives": sorted(drives.values(), key=lambda drive: drive["name"].casefold())}


def _save_import_drive_priority(payload: dict[str, Any]) -> dict[str, Any]:
    AppConfig.set_import_drive_priority(
        str(payload.get("id", "")), str(payload.get("name", "")), str(payload.get("priority", ""))
    )
    return _import_drive_settings({})


def _create_event(payload: dict[str, Any]) -> dict[str, Any]:
    event_name = str(payload.get("event_name", "")).strip()
    event_date = str(payload.get("event_date", "")).strip()
    if not event_name:
        raise ValueError("Enter an event name.")
    try:
        datetime.strptime(event_date, "%Y.%m.%d")
    except ValueError as exc:
        raise ValueError("Use the date format YYYY.MM.DD.") from exc

    destination = str(payload.get("destination", "Google Drive"))
    if destination != "Local Events Folder" and not AppConfig.SHARED_DRIVE_CONFIGURED:
        raise ValueError("Choose the shared-drive events folder in Settings first.")
    root = AppConfig.LOCAL_EVENT_ROOT if destination == "Local Events Folder" else AppConfig.EVENT_ROOT
    folders = FolderService(root)
    existing = folders.event_exists(event_date, event_name)
    if existing and not bool(payload.get("allow_overwrite", False)):
        raise ValueError("An event with this name and date already exists.")

    result = folders.create_event_folders(event_date, event_name)
    # The UI canonicalizes against its loaded suggestions. Saving an event
    # must not depend on scanning unrelated local or cloud archives again.
    metadata = MetadataService().create_metadata(
        event_name=event_name,
        event_date=event_date,
        school_year=str(payload.get("school_year", AppConfig.DEFAULT_SCHOOL_YEAR)),
        description=str(payload.get("description", "")),
        keywords_text=payload.get("keywords", []),
        grades=[str(value) for value in payload.get("grades", [])],
    )
    MetadataService().write_metadata(result.metadata_path, metadata)
    return {
        "event_folder": str(result.event_folder),
        "already_existed": existing,
        "metadata": metadata,
    }


def _inspect_existing_event(payload: dict[str, Any]) -> dict[str, str]:
    folder = Path(str(payload.get("event_folder", ""))).expanduser()
    if not folder.is_dir():
        raise ValueError("Choose an existing event folder.")

    metadata_path = folder / "Data" / "metadata.json"
    metadata = MetadataService().read_metadata(metadata_path) if metadata_path.exists() else {}
    folder_match = re.fullmatch(r"(\d{4}\.\d{2}\.\d{2}) - (.+)", folder.name)
    if not metadata and folder_match is None and not (folder / "Raw").is_dir():
        raise ValueError("Choose an event folder, not a general media folder.")

    return {
        "event_folder": str(folder.resolve()),
        "event_name": str(metadata.get("event_name") or (folder_match.group(2) if folder_match else folder.name)),
        "event_date": str(metadata.get("date") or (folder_match.group(1) if folder_match else "")),
    }


def _validate_import_paths(source: Path, event_folder: Path) -> None:
    source = source.resolve()
    event_folder = event_folder.resolve()
    if source == event_folder or event_folder.is_relative_to(source):
        raise ValueError("Choose the folder holding the original media, not the event folder or its parent.")
    if source.is_relative_to(event_folder):
        first_part = source.relative_to(event_folder).parts[0]
        if first_part in {"Raw", "Unedited JPGs", "Finals", "Data", "Smaller Videos", "Social Videos"}:
            raise ValueError("Choose unimported media, not an output folder inside the event.")


def _scan_import_selection(source: Path, payload: dict[str, Any], *, reprocess: bool = False) -> tuple[MediaScanResult, list[MediaFile]]:
    gap_minutes = max(1, int(payload.get("session_gap_minutes", 20)))
    selected_sessions = {int(value) for value in payload.get("session_indexes", [])}
    scan = ImportService().scan_media(source, gap_minutes, reprocess=reprocess)
    selected_files = [
        item
        for session in scan.sessions
        if reprocess or session.index in selected_sessions
        for item in session.files
    ]
    expected_paths = payload.get("selected_file_paths")
    if expected_paths is None:
        raise ValueError("Scan the source and select media before importing.")
    if {str(item.path) for item in selected_files} != set(expected_paths):
        raise ValueError("The selected sessions changed since the scan. Scan the source again and review the selection.")
    if not selected_files:
        raise ValueError("Select at least one media session to import.")
    return scan, selected_files


def _prepare_import(payload: dict[str, Any], on_renamed: Callable[[Path], None] | None = None
                    ) -> tuple[MediaScanResult, list[MediaFile], Path, bool]:
    source = Path(str(payload["source"]))
    event_folder = Path(str(payload["event_folder"]))
    details = payload.get("reprocess_details")
    if details is not None:
        service = EventReprocessService()
        source = service.validate_folder(source)
        if source != event_folder.resolve():
            raise ValueError("Choose the event itself as the source for reprocessing.")
        scan, _ = _scan_import_selection(source, payload, reprocess=True)
        scan = service.prepare(scan, details, on_renamed)
        return scan, list(scan.files), scan.source, True
    _validate_import_paths(source, event_folder)
    scan, selected_files = _scan_import_selection(source, payload)
    return scan, selected_files, event_folder, False


def _scan_media(payload: dict[str, Any]) -> dict[str, Any]:
    source = Path(str(payload["source"]))
    reprocess = bool(payload.get("reprocess"))
    if reprocess:
        source = EventReprocessService().validate_folder(source)
    return _scan_result(ImportService().scan_media(
        source, max(1, int(payload.get("session_gap_minutes", 20))), reprocess=reprocess,
    ))


def _import_media(
    payload: dict[str, Any],
    progress_callback: Callable[[ImportProgress], None] | None = None,
) -> dict[str, Any]:
    scan, selected_files, event_folder, reprocess = _prepare_import(payload)
    source = scan.source
    event_name = str((payload.get("reprocess_details") or payload).get("event_name", ""))

    service = ImportService()
    summary = service.import_media(
        selected_files,
        event_folder,
        source,
        Event(),
        progress_callback=progress_callback,
        skipped_count=scan.skipped_count + len(scan.files) - len(selected_files),
        event_name=event_name,
        reprocess=reprocess,
    )
    if progress_callback is not None:
        progress_callback(
            ImportProgress(
                current=len(selected_files),
                total=len(selected_files),
                message="Generating JPG previews…",
                phase="Generating previews",
            )
        )
    jpg_summary = UneditedJpgService().generate_for_event(
        event_folder,
        brightness=int(payload.get("brightness", 0)),
        photos=summary.imported_photos,
        regenerate_all=reprocess,
    )
    projects = ProjectService()
    created = projects.create_projects(event_folder, event_name, summary.photos_imported > 0, summary.videos_imported > 0)
    filmcraft = FilmcraftService().prepare(
        event_folder, projects.filmcraft_project_path(event_folder, event_name),
        newly_created=created.filmcraft_created,
        progress_callback=(lambda p: progress_callback(ImportProgress(p.current, p.total, message=p.message, phase="Preparing FilmCraft"))) if progress_callback else None,
    ) if summary.videos_imported else FilmcraftSummary()
    preparation_failures = created.failures + filmcraft.failures + filmcraft.proxy_problems
    check = ImportCheckService().finalize(scan, selected_files, summary, jpg_summary, event_folder,
                                          preparation_failures, reprocess=reprocess)
    return {
        "source": str(source),
        "event_folder": str(event_folder),
        "photos_imported": summary.photos_imported,
        "videos_imported": summary.videos_imported,
        "skipped": summary.skipped,
        "failed": summary.failed,
        "jpgs_generated": jpg_summary.generated,
        "social_videos_generated": summary.social_videos_generated,
        "social_videos_failed": summary.social_videos_failed,
        "failures": summary.failures + jpg_summary.failures + preparation_failures,
        "imported_sources": [str(path) for path in summary.imported_sources],
        "check": check,
        "filmcraft": asdict(filmcraft),
        "lightcraft_path": created.lightcraft_path,
    }


def _emit_stream_event(event_type: str, **values: object) -> None:
    print(json.dumps({"type": event_type, **values}, default=str), flush=True)


def _stream_import_media(payload: dict[str, Any]) -> None:
    try:
        scan, selected_files, event_folder, reprocess = _prepare_import(
            payload, on_renamed=lambda folder: _emit_stream_event(
                "progress", message="Preparing event structure…", phase="Preparing",
                event_folder=str(folder),
            ),
        )
        source = scan.source
        event_name = str((payload.get("reprocess_details") or payload).get("event_name", ""))
    except (OSError, ValueError, RuntimeError) as exc:
        _emit_stream_event("error", error=str(exc))
        return

    import_count = len(selected_files)
    jpeg_estimate = sum(item.media_type == "photo" for item in selected_files)
    video_estimate = sum(item.media_type == "video" for item in selected_files)
    project_estimate = int(jpeg_estimate > 0) + 2 * int(video_estimate > 0)
    overall_total = max(import_count + video_estimate + jpeg_estimate + project_estimate, 1)

    def import_progress_callback(progress: ImportProgress) -> None:
        nonlocal video_estimate, overall_total
        if progress.phase == "Creating smaller video":
            video_estimate = progress.total
            overall_total = max(import_count + video_estimate + jpeg_estimate + project_estimate, 1)
            completed = max(progress.current - 1, 0) if progress.current_file else progress.current
            fraction = 0.0
            if progress.current_file and progress.duration_seconds and progress.duration_seconds > 0:
                fraction = min(progress.encoded_seconds / progress.duration_seconds, 1.0)
            overall_completed = import_count + completed + fraction
        elif progress.phase == "Originals transferred":
            overall_completed = progress.current
        elif progress.total_bytes:
            overall_completed = max(progress.current - 1, 0) + (
                progress.current_bytes / progress.total_bytes
            )
        elif progress.current >= progress.total:
            overall_completed = progress.current
        else:
            overall_completed = max(progress.current - 1, 0)
        _emit_stream_event(
            "progress",
            current=progress.current,
            total=progress.total,
            current_file=str(progress.current_file) if progress.current_file else "",
            message=progress.message,
            current_bytes=progress.current_bytes,
            total_bytes=progress.total_bytes,
            bytes_per_second=progress.bytes_per_second,
            phase=progress.phase,
            encoded_seconds=progress.encoded_seconds,
            duration_seconds=progress.duration_seconds,
            overall_completed=overall_completed,
            overall_total=overall_total,
        )

    def jpg_progress_callback(progress: UneditedJpgProgress) -> None:
        _emit_stream_event(
            "progress",
            current=progress.current,
            total=progress.total,
            current_file=str(progress.current_file) if progress.current_file else "",
            message=progress.message or "Generating JPG previews…",
            phase="Generating previews",
            overall_completed=import_count + video_estimate + min(
                max(progress.current - 1, 0) if progress.current_file else progress.current, jpeg_estimate
            ),
            overall_total=overall_total,
        )

    try:
        _emit_stream_event(
            "progress",
            message="Preparing existing event…" if reprocess else "Preparing import…",
            phase="Preparing",
            event_folder=str(event_folder),
            overall_completed=0,
            overall_total=overall_total,
        )
        service = ImportService()
        summary = service.import_media(
            selected_files,
            event_folder,
            source,
            Event(),
            progress_callback=import_progress_callback,
            skipped_count=scan.skipped_count + len(scan.files) - len(selected_files),
            event_name=event_name,
            reprocess=reprocess,
        )
        jpg_service = UneditedJpgService()
        imported_photos = summary.imported_photos
        jpeg_estimate = len(imported_photos)
        video_estimate = summary.videos_imported
        has_photos = summary.photos_imported > 0
        has_videos = summary.videos_imported > 0
        project_estimate = int(has_photos) + int(has_videos) + int(has_videos)
        overall_total = max(import_count + video_estimate + jpeg_estimate + project_estimate, 1)
        jpg_summary = jpg_service.generate_for_event(
            event_folder,
            progress_callback=jpg_progress_callback,
            brightness=int(payload.get("brightness", 0)),
            photos=imported_photos,
            regenerate_all=reprocess,
        )
        projects_to_create = project_estimate
        if projects_to_create:
            _emit_stream_event(
                "progress",
                message="Creating editing project files…",
                phase="Creating projects",
                overall_completed=import_count + video_estimate + jpeg_estimate,
                overall_total=overall_total,
            )
        project_summary = ProjectService().create_projects(
            event_folder,
            event_name,
            has_photos,
            has_videos,
        )
        def filmcraft_progress(progress: FilmcraftProgress) -> None:
            _emit_stream_event(
                "progress", current=progress.current, total=progress.total,
                message=progress.message, phase="Preparing FilmCraft",
                overall_completed=import_count + video_estimate + jpeg_estimate + max(0, project_estimate - 1),
                overall_total=overall_total,
            )

        filmcraft = FilmcraftService().prepare(
            event_folder, ProjectService().filmcraft_project_path(event_folder, event_name),
            newly_created=project_summary.filmcraft_created, progress_callback=filmcraft_progress,
        ) if has_videos else FilmcraftSummary()
        preparation_failures = project_summary.failures + filmcraft.failures + filmcraft.proxy_problems
        check = ImportCheckService().finalize(scan, selected_files, summary, jpg_summary, event_folder,
                                              preparation_failures, reprocess=reprocess)
        outcome = {
            # Preserve the source used for this import. The UI continues to
            # monitor mounted media after an import finishes, so its selected
            # source can change before the user confirms cleanup.
            "source": str(source),
            "event_folder": str(event_folder),
            "photos_imported": summary.photos_imported,
            "videos_imported": summary.videos_imported,
            "skipped": summary.skipped,
            "failed": summary.failed,
            "jpgs_generated": jpg_summary.generated,
            "social_videos_generated": summary.social_videos_generated,
            "social_videos_failed": summary.social_videos_failed,
            "failures": summary.failures + jpg_summary.failures + preparation_failures,
            "imported_sources": [str(path) for path in summary.imported_sources],
            "check": check,
            "filmcraft": asdict(filmcraft),
            "lightcraft_path": project_summary.lightcraft_path,
        }
    except Exception as exc:
        _emit_stream_event("error", error=f"Event at {event_folder}: {exc}" if reprocess else str(exc))
        return

    _emit_stream_event(
        "progress",
        message=("Reprocessing needs attention. Review the report." if reprocess else
                 "Import finished with issues. Keep the source.") if check["warnings"] else
                ("Reprocessing complete." if reprocess else "Import complete."),
        phase="Finishing",
        overall_completed=overall_total,
        overall_total=overall_total,
    )
    _emit_stream_event("completed", outcome=outcome)


def _prepare_filmcraft(payload: dict[str, Any], progress: Callable[[FilmcraftProgress], None] | None = None) -> dict[str, Any]:
    event = Path(str(payload["event_folder"]))
    if not (event / "Raw").is_dir():
        raise ValueError("Choose an existing ECC event folder containing Raw.")
    metadata = event / "Data" / "metadata.json"
    name = str(json.loads(metadata.read_text()).get("event_name", "")) if metadata.exists() else ""
    projects = ProjectService()
    clean_name = projects._safe_filename(name or projects._event_name_from_folder(event))
    created, _ = projects.create_filmcraft_project(event, clean_name)
    return asdict(FilmcraftService().prepare(event, projects.filmcraft_project_path(event, clean_name),
                                           newly_created=created, progress_callback=progress))


def _stream_prepare_filmcraft(payload: dict[str, Any]) -> None:
    try:
        result = _prepare_filmcraft(payload, lambda p: _emit_stream_event("progress", message=p.message, current=p.current, total=p.total))
        _emit_stream_event("completed", result=result)
    except Exception as exc:
        _emit_stream_event("error", error=str(exc))


def _generate_jpgs(payload: dict[str, Any]) -> dict[str, Any]:
    summary = UneditedJpgService().generate_for_event(
        Path(str(payload["event_folder"])),
        regenerate_all=bool(payload.get("regenerate_all", False)),
        brightness=int(payload.get("brightness", 0)),
    )
    return asdict(summary)


def _stream_generate_jpgs(payload: dict[str, Any]) -> None:
    def progress_callback(progress: UneditedJpgProgress) -> None:
        _emit_stream_event(
            "progress",
            current=progress.current,
            total=progress.total,
            current_file=str(progress.current_file) if progress.current_file else "",
            message=progress.message or "Generating JPGs…",
        )

    try:
        _emit_stream_event("progress", current=0, total=0, message="Preparing JPGs…")
        summary = UneditedJpgService().generate_for_event(
            Path(str(payload["event_folder"])),
            regenerate_all=bool(payload.get("regenerate_all", False)),
            brightness=int(payload.get("brightness", 0)),
            progress_callback=progress_callback,
        )
    except Exception as exc:
        _emit_stream_event("error", error=str(exc))
        return

    _emit_stream_event("completed", result=asdict(summary))


def _stream_generate_social_videos(payload: dict[str, Any]) -> None:
    def progress_callback(progress: SocialVideoProgress) -> None:
        _emit_stream_event(
            "progress", current=progress.current, total=progress.total,
            current_file=str(progress.current_file) if progress.current_file else "",
            message=progress.message,
            encoded_seconds=progress.encoded_seconds,
            duration_seconds=progress.duration_seconds,
        )

    try:
        _emit_stream_event("progress", current=0, total=0, message="Preparing staff video copies…")
        summary = SocialVideoService().generate_for_event(
            Path(str(payload["event_folder"])),
            regenerate_all=bool(payload.get("regenerate_all", False)),
            progress_callback=progress_callback,
        )
    except Exception as exc:
        _emit_stream_event("error", error=str(exc))
        return
    _emit_stream_event("completed", result=asdict(summary))


def _cleanup_imported_media(
    payload: dict[str, Any],
    progress_callback: Callable[[SourceCleanupProgress], None] | None = None,
) -> dict[str, Any]:
    result = SourceCleanupService().cleanup_imported_files(
        [Path(str(path)) for path in payload.get("files", [])],
        Path(str(payload["source"])),
        Path(str(payload["import_receipt"])) if payload.get("import_receipt") else None,
        progress_callback,
    )
    return asdict(result)


def _stream_cleanup_imported_media(payload: dict[str, Any]) -> None:
    def progress_callback(progress: SourceCleanupProgress) -> None:
        _emit_stream_event("progress", progress=asdict(progress))

    try:
        result = _cleanup_imported_media(payload, progress_callback)
    except Exception as exc:
        _emit_stream_event("error", error=str(exc))
        return
    _emit_stream_event("completed", result=result)


def _update_media_counts(payload: dict[str, Any]) -> dict[str, Any]:
    root = str(payload.get("event_root", "")).strip()
    if not root:
        raise ValueError("Choose an event folder first.")
    result = MediaCountService().update_event_root_counts(Path(root))
    return {
        "found": result.found,
        "updated": result.updated,
        "unchanged": result.unchanged,
        "failed": result.failed,
        "failures": [error.message for error in result.errors],
    }


def _sync_google_sheets(payload: dict[str, Any]) -> dict[str, Any]:
    root = str(payload.get("event_root", "")).strip()
    if not root:
        raise ValueError("Choose an event folder first.")
    result = SyncService().sync_event_root(Path(root))
    return {
        "found": result.found,
        "synced": result.synced,
        "partial": result.partial,
        "failed": result.failed,
        "failures": [
            f"{error.event_folder.name}: {error.message}" for error in result.errors
        ],
    }


def _archive_candidates(payload: dict[str, Any]) -> dict[str, Any]:
    source_root = Path(str(payload["source_root"])).expanduser()
    archive_root = Path(str(payload["archive_root"])).expanduser()
    candidates = ArchiveService().discover_candidates(source_root, archive_root)
    return {
        "candidates": [
            {
                "source": str(candidate.source),
                "year": candidate.year,
                "name": candidate.name,
                "destination": str(candidate.destination),
                "already_archived": candidate.already_archived,
                "destination_exists": candidate.destination_exists,
            }
            for candidate in candidates
        ]
    }


def _archive_events(payload: dict[str, Any]) -> dict[str, Any]:
    source_root = Path(str(payload["source_root"])).expanduser()
    archive_root = Path(str(payload["archive_root"])).expanduser()
    event_folders = [
        Path(str(path)).expanduser() for path in payload.get("event_folders", [])
    ]
    if not event_folders:
        raise ValueError("Select at least one event to archive.")

    result = ArchiveService().archive_events(source_root, archive_root, event_folders)
    return {
        "source_root": str(result.source_root),
        "archive_root": str(result.archive_root),
        "selected": result.selected,
        "moved": result.moved,
        "skipped": result.skipped,
        "failed": result.failed,
        "results": [
            {
                "source": str(item.source),
                "destination": str(item.destination),
                "status": item.status,
                "message": item.message,
            }
            for item in result.results
        ],
    }


def _download_event(payload: dict[str, Any]) -> dict[str, Any]:
    destination = ArchiveService().download_event(
        Path(str(payload["event_folder"])).expanduser(),
        Path(str(payload["source_root"])).expanduser(),
        Path(str(payload["archive_root"])).expanduser(),
    )
    return {"destination": str(destination)}


def _dispatch(command: str, payload: dict[str, Any]) -> dict[str, Any]:
    commands: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
        "config": lambda _payload: _config(),
        "available_sources": _available_sources,
        "import_drive_settings": _import_drive_settings,
        "save_import_drive_priority": _save_import_drive_priority,
        "create_event": _create_event,
        "inspect_existing_event": _inspect_existing_event,
        "inspect_reprocess_event": lambda values: EventReprocessService().inspect(Path(str(values["event_folder"]))),
        "scan_media": _scan_media,
        "import_media": _import_media,
        "generate_jpgs": _generate_jpgs,
        "prepare_filmcraft": _prepare_filmcraft,
        "cleanup_imported_media": _cleanup_imported_media,
        "eject_source": lambda values: asdict(SourceCleanupService().eject_source(Path(str(values["source"])))),
        "update_media_counts": _update_media_counts,
        "sync_google_sheets": _sync_google_sheets,
        "archive_candidates": _archive_candidates,
        "archive_events": _archive_events,
        "download_event": _download_event,
        "save_settings": _save_settings,
        "search_events": _search_events,
        "keyword_vocabulary": lambda _payload: {"entries": [asdict(entry) for entry in _event_keyword_vocabulary().entries]},
        "hero_list": lambda _values: {"assets": HeroLibraryService().list_assets()},
        "hero_scan": lambda values: HeroLibraryService().scan(values.get("roots")),
        "hero_refresh": lambda values: HeroLibraryService().refresh(values.get("limit")),
        "hero_workspace": lambda _values: HeroLibraryService().ensure_catalog(),
        "hero_update": lambda values: HeroLibraryService().update_with_summary(
            values.get("asset_ids", []), values.get("changes", {})
        ),
        "hero_remove": lambda values: {"assets": HeroLibraryService().remove(values.get("asset_ids", []))},
        "hero_untag": lambda values: HeroLibraryService().untag(values.get("asset_ids", [])),
        "hero_restore": lambda values: {"assets": HeroLibraryService().restore(values.get("asset_ids", []))},
        "hero_stage": lambda values: {"assets": HeroLibraryService().stage(values.get("asset_ids", []))},
        "hero_match_exports": lambda _values: HeroLibraryService().match_exports(),
        "hero_publish": lambda values: {"assets": HeroLibraryService().publish(values.get("asset_ids", []))},
        "hero_push_batch": lambda values: HeroLibraryService().push_batch(values.get("asset_ids", [])),
        "hero_push_originals": lambda values: HeroLibraryService().push_originals(values.get("asset_ids", [])),
        "hero_rename_published": lambda values: HeroLibraryService().rename_published(bool(values.get("dry_run", False))),
        "hero_reorganize": lambda values: HeroLibraryService().reorganize_published(values.get("asset_ids")),
        "hero_audit_drive": lambda values: HeroLibraryService().audit_drive(section_review=bool(values.get("section_review"))),
        "hero_adopt_drive": lambda values: HeroLibraryService().adopt_drive(values.get("paths", [])),
        "hero_save_settings": _save_hero_settings,
    }
    try:
        return commands[command](payload)
    except KeyError as exc:
        raise ValueError(f"Unknown backend command: {command}") from exc


def _save_hero_settings(payload: dict[str, Any]) -> dict[str, Any]:
    AppConfig.set_hero_settings(
        payload.get("source_roots", []),
        str(payload.get("workspace_root", "")),
        str(payload.get("publish_root", "")),
    )
    return _config()


def _save_settings(payload: dict[str, Any]) -> dict[str, Any]:
    AppConfig.set_event_roots(
        str(payload.get("multimedia_events_root", "")),
        str(payload.get("local_events_root", "")),
    )
    AppConfig.set_default_event_year(str(payload.get("default_event_year", "")))
    AppConfig.set_google_sheets(
        str(payload.get("google_sheets_credentials_file", "")),
        str(payload.get("google_sheets_spreadsheet_id", "")),
        str(payload.get("google_sheets_worksheet_name", "Events")),
    )
    AppConfig.set_project_templates(
        str(payload.get("lightroom_template_dir", "")),
        str(payload.get("premiere_template", "")),
    )
    return _config()


def _search_events(payload: dict[str, Any]) -> dict[str, Any]:
    index = MetadataSearchService().build_index(
        _search_roots(str(payload.get("source", "All event folders")))
    )
    return {
        "records": [_record(record) for record in index.records],
        "suggestions": index.suggestions,
        "school_years": index.school_years,
        "grades": index.grades,
        "keywords": index.keywords,
        "errors": index.errors,
    }


def _event_keyword_vocabulary() -> KeywordVocabulary:
    roots = _search_roots("All event folders")
    for index, root in enumerate(AppConfig.HERO_SOURCE_ROOTS, start=1):
        roots[f"Hero photo source {index}"] = Path(root)
    index = MetadataSearchService().build_index(roots)
    return KeywordVocabulary.from_events(index.records)


def main() -> None:
    try:
        request = json.load(sys.stdin)
        if not isinstance(request, dict):
            raise ValueError("The request must be a JSON object.")
        command = str(request.get("command", ""))
        payload = request.get("payload", {})
        if command == "import_media_stream":
            _stream_import_media(payload)
            return
        if command == "cleanup_imported_media_stream":
            _stream_cleanup_imported_media(payload)
            return
        if command == "generate_jpgs_stream":
            _stream_generate_jpgs(payload)
            return
        if command == "generate_social_videos_stream":
            _stream_generate_social_videos(payload)
            return
        if command == "prepare_filmcraft_stream":
            _stream_prepare_filmcraft(payload)
            return
        data = _dispatch(command, payload)
        print(json.dumps({"ok": True, "data": data}, default=str))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))


if __name__ == "__main__":
    main()
