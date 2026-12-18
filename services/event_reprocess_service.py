"""Prepare staff-created event folders for ECC's in-place media import."""

import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from config.config import AppConfig
from services.file_publication import publish_new_file
from services.folder_service import FolderService
from services.importer import MediaScanResult
from services.keyword_service import KeywordVocabulary
from services.metadata_service import MetadataService


class EventReprocessService:
    def inspect(self, folder: Path) -> dict[str, Any]:
        folder = self.validate_folder(folder)
        metadata = self._read_metadata(folder)
        match = re.fullmatch(r"(\d{4}\.\d{2}\.\d{2}) - (.+)", folder.name)
        return {
            "event_folder": str(folder),
            "event_name": str(metadata.get("event_name") or (match.group(2) if match else folder.name)),
            "event_date": str(metadata.get("date") or (match.group(1) if match else "")),
            "school_year": str(metadata.get("school_year") or ""),
            "description": str(metadata.get("description") or ""),
            "keywords": KeywordVocabulary().canonicalize(metadata.get("keywords", [])),
            "grades": [str(value) for value in metadata["grades"]] if isinstance(metadata.get("grades"), list) else [],
        }

    def validate_folder(self, folder: Path) -> Path:
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError("Choose a regular event folder.")
        folder = folder.resolve()
        roots = [AppConfig.LOCAL_EVENTS_ROOT, AppConfig.LOCAL_EVENT_ROOT]
        if AppConfig.SHARED_DRIVE_CONFIGURED:
            roots += [AppConfig.MULTIMEDIA_EVENTS_ROOT, AppConfig.EVENT_ROOT]
        if folder.is_mount() or any(root.resolve().is_relative_to(folder) for root in roots):
            raise ValueError("Choose a single event folder inside the events directory.")
        if any(folder.parent == root.resolve() for root in roots) and re.fullmatch(
            r"\d{4}[-–]\d{2,4}", folder.name
        ):
            raise ValueError("Choose a single event folder, rather than a school-year folder.")
        for relative in ("Data", "Data/Import Checks", "Raw", "Raw/Photos", "Raw/Videos", "Raw/Smaller Videos",
                         "Unedited JPGs", "Unedited JPGs/Photos", "Finals", "Smaller Videos",
                         "Social Videos"):
            path = folder / relative
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                raise ValueError(f"Expected a regular event directory: {path}")
        for relative in ("Data/metadata.json", "Data/import.log"):
            path = folder / relative
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise ValueError(f"Expected a regular file: {path}")
        return folder

    @staticmethod
    def _read_metadata(folder: Path) -> dict[str, object]:
        path = folder / "Data" / "metadata.json"
        return MetadataService().read_metadata(path) if path.exists() else {}

    def prepare(self, scan: MediaScanResult, details: dict[str, Any],
                on_renamed: Callable[[Path], None] | None = None) -> MediaScanResult:
        """Rename the chosen folder, create its layout, and rebase the reviewed scan."""
        folder = self.validate_folder(scan.source)
        name = str(details.get("event_name", "")).strip()
        date = str(details.get("event_date", "")).strip()
        if not name or any(character in name for character in "/\\:\0"):
            raise ValueError("Enter an event name without path separators or colons.")
        if not re.fullmatch(r"\d{4}\.\d{2}\.\d{2}", date):
            raise ValueError("Use the date format YYYY.MM.DD.")
        datetime.strptime(date, "%Y.%m.%d")
        if not scan.files or scan.failures or any(item.path.is_symlink() for item in scan.files):
            raise ValueError("Resolve source read issues or linked media before reprocessing the event.")
        if any(path.name == "metadata.json" and path.parent.name == "Data" and
               path.parent.parent != folder for path in scan.other_files):
            raise ValueError("The selected folder contains another ECC event. Choose one event at a time.")
        folders = FolderService(folder.parent)
        destination = folders.get_event_folder(date, name)
        metadata_service = MetadataService()
        metadata = self._read_metadata(folder)
        updated = metadata_service.create_metadata(
            event_name=name, event_date=date,
            school_year=str(details.get("school_year", AppConfig.DEFAULT_SCHOOL_YEAR)),
            description=str(details.get("description", "")),
            keywords_text=details.get("keywords", []),
            grades=[str(value) for value in details.get("grades", [])],
        )
        # Retain the identity, creation date and any other existing event fields.
        metadata = {**updated, **metadata}
        for key in ("event_name", "date", "school_year", "description", "keywords", "grades", "last_modified"):
            metadata[key] = updated[key]
        if destination != folder:
            if os.path.lexists(destination):
                if destination.is_symlink() or not destination.samefile(folder):
                    raise FileExistsError(f"An event already exists at {destination}. Choose a different name or date.")
                folder.rename(destination)  # A case-only rename on macOS.
            elif not publish_new_file(folder, destination):
                raise FileExistsError(f"An event already exists at {destination}.")
        if on_renamed:
            on_renamed(destination)
        try:
            result = folders.create_event_folders(date, name)
            with tempfile.TemporaryDirectory(prefix=".event-metadata-", dir=result.metadata_path.parent) as directory:
                staged = Path(directory) / "metadata.json"
                metadata_service.write_metadata(staged, metadata)
                os.replace(staged, result.metadata_path)
        except Exception as exc:
            raise RuntimeError(f"Could not prepare the event at {destination}: {exc}") from exc

        def rebase(path: Path) -> Path:
            return destination / path.relative_to(folder)

        files = {item.path: replace(item, path=rebase(item.path)) for item in scan.files}
        return replace(
            scan, source=destination, files=tuple(files.values()),
            sessions=tuple(replace(session, files=tuple(files[item.path] for item in session.files))
                           for session in scan.sessions),
            other_files=tuple(rebase(path) for path in scan.other_files),
        )
