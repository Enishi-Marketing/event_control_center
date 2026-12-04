import platform
import plistlib
import subprocess
from dataclasses import dataclass
from pathlib import Path

from config.config import AppConfig


@dataclass(frozen=True)
class ImportSource:
    """A folder-like source that can be scanned for importable media."""

    name: str
    path: Path
    is_removable: bool = False
    drive_id: str = ""
    priority: str = "normal"


class DriveDetector:
    """Detects removable media and user-selectable import sources."""

    def available_sources(self) -> list[ImportSource]:
        return sorted(
            (source for source in self.detected_drives() if source.priority != "ignore"),
            key=lambda source: source.priority == "last",
        )

    def detected_drives(self) -> list[ImportSource]:
        """List eligible volumes even when hidden from automatic source detection."""
        sources: list[ImportSource] = []

        for root in self._candidate_roots():
            sources.extend(self._mounted_sources(root))

        return sources

    def removable_mount(self, source: Path) -> Path | None:
        """Return the actual removable volume containing a selected path."""
        source = source.resolve()
        for root in self._candidate_roots():
            try:
                relative = source.relative_to(root)
            except ValueError:
                continue
            if relative.parts:
                mount = root / relative.parts[0]
                if self._importable_source(root, mount) is not None:
                    return mount
        return None

    def _candidate_roots(self) -> tuple[Path, ...]:
        return (Path("/Volumes"), Path("/media"), Path("/mnt"))

    def _mounted_sources(self, root: Path) -> list[ImportSource]:
        if not root.exists():
            return []

        sources: list[ImportSource] = []
        try:
            children = sorted(root.iterdir(), key=lambda path: path.name.casefold())
        except OSError:
            return []

        for child in children:
            if child.is_dir() and (source := self._importable_source(root, child)) is not None:
                sources.append(source)

        return sources

    def _importable_source(self, root: Path, child: Path) -> ImportSource | None:
        if root == Path("/Volumes") and child.name == "Macintosh HD":
            return None
        if child.name.startswith("."):
            return None

        drive_id = str(child)
        if root == Path("/Volumes") and platform.system() == "Darwin":
            try:
                result = subprocess.run(
                    ["diskutil", "info", "-plist", str(child)],
                    check=True,
                    capture_output=True,
                    timeout=5,
                )
                info = plistlib.loads(result.stdout)
            except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError):
                return None
            if not (
                info.get("Ejectable")
                and info.get("WritableVolume")
                and not info.get("Internal")
                and str(info.get("BusProtocol", "")).casefold() != "disk image"
            ):
                return None
            if volume_uuid := info.get("VolumeUUID"):
                drive_id = str(volume_uuid).lower()

        preference = AppConfig.IMPORT_DRIVE_PREFERENCES.get(drive_id)
        priority = preference["priority"] if preference else "normal"
        return ImportSource(child.name, child, is_removable=True, drive_id=drive_id, priority=priority)
