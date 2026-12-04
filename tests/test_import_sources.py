import json
import plistlib
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from backend_bridge import _dispatch, _inspect_existing_event, _validate_import_paths
from config.config import AppConfig
from services.drive_detector import DriveDetector


class ImportSourceTests(unittest.TestCase):
    def test_existing_event_can_be_selected_without_changing_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "2026.09.29 - Arts Day"
            metadata_path = event / "Data" / "metadata.json"
            metadata_path.parent.mkdir(parents=True)
            metadata = {"event_name": "Arts Day", "date": "2026.09.29", "description": "Keep me"}
            metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

            result = _inspect_existing_event({"event_folder": str(event)})

            self.assertEqual(result["event_folder"], str(event.resolve()))
            self.assertEqual(result["event_name"], "Arts Day")
            self.assertEqual(result["event_date"], "2026.09.29")
            self.assertEqual(json.loads(metadata_path.read_text(encoding="utf-8")), metadata)

    def test_import_rejects_scanning_its_own_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "2026.09.29 - Arts Day"
            photos = event / "Raw" / "Photos"
            photos.mkdir(parents=True)

            with self.assertRaisesRegex(ValueError, "original media"):
                _validate_import_paths(event, event)
            with self.assertRaisesRegex(ValueError, "output folder"):
                _validate_import_paths(photos, event)

            social = event / "Raw" / "Smaller Videos"
            social.mkdir()
            with self.assertRaisesRegex(ValueError, "output folder"):
                _validate_import_paths(social, event)

            unimported = event / "To Import"
            unimported.mkdir()
            _validate_import_paths(unimported, event)

    def test_disk_images_are_not_detected_as_cards(self) -> None:
        detector = DriveDetector()

        def disk_info(bus: str, writable: bool) -> CompletedProcess[bytes]:
            data = plistlib.dumps({
                "Ejectable": True,
                "WritableVolume": writable,
                "Internal": False,
                "BusProtocol": bus,
            })
            return CompletedProcess(["diskutil"], 0, stdout=data)

        with patch("services.drive_detector.platform.system", return_value="Darwin"), patch(
            "services.drive_detector.subprocess.run", return_value=disk_info("Disk Image", False)
        ):
            self.assertIsNone(detector._importable_source(Path("/Volumes"), Path("/Volumes/Installer")))

        with patch("services.drive_detector.platform.system", return_value="Darwin"), patch(
            "services.drive_detector.subprocess.run", return_value=disk_info("USB", True)
        ):
            self.assertIsNotNone(detector._importable_source(Path("/Volumes"), Path("/Volumes/Camera Card")))

    def test_auto_detection_sorts_last_and_omits_ignored_drives(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "Archive"
            backup = root / "Backup"
            camera = root / "Camera"
            for drive in (archive, backup, camera):
                drive.mkdir()
            preferences = {
                str(archive): {"name": "Archive", "priority": "last"},
                str(backup): {"name": "Backup", "priority": "ignore"},
            }

            with patch.object(DriveDetector, "_candidate_roots", return_value=(root,)), patch.object(
                AppConfig, "IMPORT_DRIVE_PREFERENCES", preferences
            ):
                sources = _dispatch("available_sources", {})["sources"]
                self.assertEqual([(item["name"], item["priority"]) for item in sources], [
                    ("Camera", "normal"), ("Archive", "last"),
                ])

                settings = _dispatch("import_drive_settings", {})["drives"]
                self.assertEqual([(item["name"], item["priority"]) for item in settings], [
                    ("Archive", "last"), ("Backup", "ignore"), ("Camera", "normal"),
                ])

    def test_volume_rule_survives_rename_and_can_be_cleared_while_disconnected(self) -> None:
        info = plistlib.dumps({
            "Ejectable": True, "WritableVolume": True, "Internal": False,
            "VolumeUUID": "36C626C9-376E-45DE-9B8A-284C38B553CA",
        })
        detector = DriveDetector()
        root = Path("/Volumes")
        with tempfile.TemporaryDirectory() as directory, patch.object(
            AppConfig, "LOCAL_SETTINGS_PATH", Path(directory) / "local_settings.conf"
        ), patch.object(AppConfig, "IMPORT_DRIVE_PREFERENCES", {}), patch.object(
            DriveDetector, "detected_drives", return_value=[]
        ), patch("services.drive_detector.platform.system", return_value="Darwin"), patch(
            "services.drive_detector.subprocess.run", return_value=CompletedProcess(["diskutil"], 0, stdout=info)
        ):
            original = detector._importable_source(root, root / "Events Drive")
            result = _dispatch("save_import_drive_priority", {
                "id": original.drive_id, "name": original.name, "priority": "ignore",
            })
            renamed = detector._importable_source(root, root / "Events Archive")

            self.assertEqual(renamed.priority, "ignore")
            self.assertIsNone(result["drives"][0]["path"])
            saved = AppConfig.LOCAL_SETTINGS_PATH.read_text(encoding="utf-8").split("=", 1)[1]
            self.assertEqual(json.loads(saved)[original.drive_id]["priority"], "ignore")

            result = _dispatch("save_import_drive_priority", {
                "id": original.drive_id, "name": original.name, "priority": "normal",
            })
            self.assertEqual(result["drives"], [])
            self.assertEqual(detector._importable_source(root, root / "Events Archive").priority, "normal")


if __name__ == "__main__":
    unittest.main()
