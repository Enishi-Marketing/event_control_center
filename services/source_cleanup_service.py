import platform
import json
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock

from services.drive_detector import DriveDetector
from services.hash_service import HashService
from services.importer import ImportService


@dataclass
class SourceCleanupResult:
    """Outcome of deleting imported source files and ejecting the source."""

    deleted: int = 0
    delete_failures: list[str] = field(default_factory=list)
    ejected: bool = False
    eject_message: str = ""


@dataclass(frozen=True)
class SourceCleanupProgress:
    phase: str
    message: str
    current: int = 0
    total: int = 0
    current_file: Path | None = None
    verified_bytes: int = 0
    total_bytes: int = 0


FileFingerprint = tuple[int, int, int, int, int]
CleanupRecord = tuple[Path, Path, Path, list[FileFingerprint]]


class SourceCleanupService:
    """Deletes verified imported files from a source and ejects removable media."""

    def cleanup_imported_files(
        self,
        files: list[Path],
        source: Path,
        import_receipt: Path | None = None,
        progress_callback: Callable[[SourceCleanupProgress], None] | None = None,
    ) -> SourceCleanupResult:
        result = SourceCleanupResult()
        if progress_callback is not None:
            progress_callback(SourceCleanupProgress("Checking card", "Checking the card and import report…"))
        mount_path = self.ejectable_mount(source)
        if mount_path is None:
            result.eject_message = "Source is not a recognized removable mount; no files were deleted."
            return result

        try:
            records = self._validate_receipt(import_receipt, source, files, progress_callback)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            result.delete_failures.append(str(exc))
            result.eject_message = "Cleanup blocked; no files were deleted. Keep the source and review the import count check."
            return result

        # Validate the entire batch before deleting the first file. Both original
        # copies must still match; conversion success alone is never sufficient.
        total = len(records)
        if progress_callback is not None:
            progress_callback(SourceCleanupProgress("Deleting verified files", "All originals verified. Deleting from the card…", total=total))
        for record in records:
            path, destination, conversion, fingerprints = record
            try:
                if [self._fingerprint(p) for p in (path, destination, conversion)] != fingerprints:
                    raise ValueError("files changed after verification")
                path.unlink()
                result.deleted += 1
                if progress_callback is not None:
                    progress_callback(SourceCleanupProgress(
                        "Deleting verified files", "Deleting verified originals from the card…",
                        result.deleted, total, path,
                    ))
            except (OSError, ValueError) as exc:
                result.delete_failures.append(f"{path}: {exc}")
                break

        if not result.delete_failures:
            if progress_callback is not None:
                progress_callback(SourceCleanupProgress("Ejecting card", "Waiting for macOS to eject the card…", total, total))
            result.ejected, result.eject_message = self._eject(mount_path)
        else:
            result.eject_message = "Cleanup stopped because files changed or could not be deleted. Keep the remaining source files."
        return result

    def eject_source(self, source: Path) -> SourceCleanupResult:
        """Retry normal ejection independently of media deletion."""
        mount_path = self.ejectable_mount(source)
        if mount_path is None:
            return SourceCleanupResult(eject_message="Source is no longer a recognized removable mount.")
        ejected, message = self._eject(mount_path)
        return SourceCleanupResult(ejected=ejected, eject_message=message)

    def _validate_receipt(
        self, receipt_path: Path | None, source: Path, files: list[Path],
        progress_callback: Callable[[SourceCleanupProgress], None] | None = None,
    ) -> list[CleanupRecord]:
        if receipt_path is None:
            raise ValueError("A completed import count check is required for cleanup.")
        receipt_path = receipt_path.resolve(strict=True)
        if receipt_path.parent.name != "Import Checks" or receipt_path.parent.parent.name != "Data":
            raise ValueError("Invalid import count report location.")
        event = receipt_path.parents[2]
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if receipt["version"] != 2 or Path(receipt["source"]).resolve() != source.resolve():
            raise ValueError("The import count check belongs to a different source.")
        if Path(receipt["event_folder"]).resolve() != event or receipt["check"]["cleanup_allowed"] is not True:
            raise ValueError("Import count check has warnings; source cleanup is disabled.")
        entries = receipt["records"]
        requested = {p.resolve() for p in files}
        verified = {Path(entry["source"]) for entry in entries}
        if not entries or len(verified) != len(entries) or requested != verified:
            raise ValueError("Cleanup files do not match this import count check.")
        scanner = ImportService()
        expected_paths = set(receipt["source_media"])
        self._validate_inventory(source, scanner, expected_paths, verified)
        validated: list[CleanupRecord] = []
        for entry in entries:
            path = Path(entry["source"])
            destination = Path(entry["destination"])
            conversion = Path(entry["conversion"])
            media_type = scanner._media_type(path)
            if media_type is None or entry["media_type"] != media_type:
                raise ValueError(f"{path}: cleanup can only delete imported photos and videos")
            folder = "Photos" if media_type == "photo" else "Videos"
            conversion_folder = event / "Unedited JPGs" / "Photos" if folder == "Photos" else event / "Raw" / "Smaller Videos"
            if (not self._is_within(path, source)
                or not destination.resolve().is_relative_to(event / "Raw" / folder)
                or not conversion.resolve().is_relative_to(conversion_folder)):
                raise ValueError(f"{path}: invalid source or archive location")
            for candidate in (path, destination, conversion):
                if candidate.is_symlink() or not candidate.is_file():
                    raise ValueError(f"{candidate}: missing file or symbolic link")
            if conversion.stat().st_size == 0:
                raise ValueError(f"{conversion}: conversion is empty")
            fingerprints = [self._fingerprint(p) for p in (path, destination, conversion)]
            if fingerprints[0][2] != fingerprints[1][2]:
                raise ValueError(f"{path}: source and archive sizes no longer match")
            validated.append((path, destination, conversion, fingerprints))

        self._verify_originals(validated, progress_callback)
        # A large import can take minutes to re-hash. Recheck the entire
        # inventory and the validated file identities before the first deletion.
        self._validate_inventory(source, scanner, expected_paths, verified)
        for path, destination, conversion, fingerprints in validated:
            if [self._fingerprint(p) for p in (path, destination, conversion)] != fingerprints:
                raise ValueError(f"{path}: files changed during verification")
        return validated

    @staticmethod
    def _validate_inventory(source: Path, scanner: ImportService, expected_paths: set[str],
                            verified: set[Path]) -> None:
        failures: list[str] = []
        current = scanner._walk_source(source, failures, media_only=True)
        relative_paths = {str(p.relative_to(source)) for p in current}
        if failures or any(p.is_symlink() for p in current) or relative_paths != expected_paths:
            raise ValueError("Photos or videos on the source changed. Scan and check the source again.")
        if not verified.issubset({p.resolve() for p in current}):
            raise ValueError("Cleanup files do not match the photos and videos on the source.")

    def _verify_originals(self, records: list[CleanupRecord],
                          progress_callback: Callable[[SourceCleanupProgress], None] | None) -> None:
        hashes = HashService()
        total = len(records)
        total_bytes = sum(fingerprints[0][2] + fingerprints[1][2]
                          for _, _, _, fingerprints in records)
        verified_bytes = 0
        last_emit = 0.0
        lock = Lock()
        for index, (path, destination, conversion, fingerprints) in enumerate(records):
            def emit(current: int) -> None:
                if progress_callback is not None:
                    progress_callback(SourceCleanupProgress(
                        "Verifying originals", "Rechecking the card and archived originals with SHA-256…",
                        current, total, path, verified_bytes, total_bytes,
                    ))

            def count_bytes(count: int) -> None:
                nonlocal verified_bytes, last_emit
                with lock:
                    verified_bytes += count
                    now = time.monotonic()
                    if now - last_emit >= 0.25:
                        emit(index)
                        last_emit = now

            emit(index)
            if not hashes.verify_concurrently(path, destination, count_bytes):
                raise ValueError(f"{path}: source and archive hashes no longer match")
            if [self._fingerprint(p) for p in (path, destination, conversion)] != fingerprints:
                raise ValueError(f"{path}: files changed during verification")
            emit(index + 1)

    @staticmethod
    def _fingerprint(path: Path) -> FileFingerprint:
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def ejectable_mount(self, source: Path) -> Path | None:
        return DriveDetector().removable_mount(source)

    def _is_within(self, path: Path, source: Path) -> bool:
        try:
            path.resolve().relative_to(source.resolve())
        except ValueError:
            return False
        return True

    def _eject(self, mount_path: Path) -> tuple[bool, str]:
        is_macos = platform.system() == "Darwin"
        if is_macos:
            command = ["diskutil", "eject", str(mount_path)]
        else:
            command = ["umount", str(mount_path)]

        for attempt in range(3):
            try:
                completed = subprocess.run(
                    command,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return False, str(exc)

            # diskutil can split its failure reason between stdout and stderr.
            output = "\n".join(
                part.strip() for part in (completed.stdout, completed.stderr) if part and part.strip()
            )
            if completed.returncode == 0:
                return True, output or f"Ejected {mount_path}"

            quick_look_busy = is_macos and any(
                "dissented by" in line.casefold() and "quicklookuiservice" in line.casefold()
                for line in output.splitlines()
            )
            if not quick_look_busy:
                return False, output or f"Eject failed for {mount_path}"
            if attempt < 2:
                # Give the preview service time to release its handles. Retry
                # only normal ejection, never deletion or a forced unmount.
                time.sleep(attempt + 1)

        return False, (
            "macOS Quick Look is still using the card. Close Quick Look previews "
            "and Finder windows showing the card, then eject the card in Finder. "
            "Wait for ejection to succeed before pulling it.\n\n" + output
        )
