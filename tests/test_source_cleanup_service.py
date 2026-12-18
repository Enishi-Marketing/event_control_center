from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
import tempfile
import unittest
from unittest.mock import call, patch

from services.source_cleanup_service import SourceCleanupService


QUICK_LOOK_BUSY = (
    "Unmount of disk4 failed: at least one volume could not be unmounted\n"
    "Unmount was dissented by PID 1325 "
    "(/System/Library/Frameworks/QuickLookUI.framework/Versions/A/"
    "XPCServices/QuickLookUIService.xpc/Contents/MacOS/QuickLookUIService)\n"
    "Dissenter parent PPID 1 (/sbin/launchd)"
)


class SourceCleanupServiceTests(unittest.TestCase):
    def test_nonremovable_folder_is_never_deleted(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            photo = source / "photo.jpg"
            photo.write_bytes(b"media")
            service = SourceCleanupService()

            with patch.object(service, "ejectable_mount", return_value=None):
                result = service.cleanup_imported_files([photo], source)

            self.assertTrue(photo.exists())
            self.assertEqual(result.deleted, 0)
            self.assertFalse(result.ejected)
            self.assertIn("no files were deleted", result.eject_message)

    def test_cleanup_without_count_receipt_preserves_every_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "card"
            source.mkdir()
            verified = source / "DCIM" / "IMG_0001.CR3"
            verified.parent.mkdir()
            verified.write_bytes(b"media")
            outside = root / "do-not-delete.CR3"
            outside.write_bytes(b"media")

            service = SourceCleanupService()
            with patch.object(service, "ejectable_mount", return_value=source), patch.object(
                service, "_eject", return_value=(True, "Ejected card")
            ):
                result = service.cleanup_imported_files([verified, outside], source)

            self.assertTrue(verified.exists())
            self.assertTrue(outside.exists())
            self.assertEqual(result.deleted, 0)
            self.assertFalse(result.ejected)
            self.assertIn("count check", result.delete_failures[0])

    def test_eject_uses_diskutil_on_macos(self):
        service = SourceCleanupService()
        with patch("services.source_cleanup_service.platform.system", return_value="Darwin"), patch(
            "services.source_cleanup_service.subprocess.run",
            return_value=CompletedProcess(
                ["diskutil", "eject", "/Volumes/Camera Card"],
                0,
                stdout="Disk ejected\n",
                stderr="",
            ),
        ) as run:
            ejected, message = service._eject(Path("/Volumes/Camera Card"))

        self.assertTrue(ejected)
        self.assertEqual(message, "Disk ejected")
        self.assertEqual(
            run.call_args.args[0], ["diskutil", "eject", "/Volumes/Camera Card"]
        )

    def test_eject_only_retry_does_not_delete_or_verify_media(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            photo = source / "unselected.jpg"
            photo.write_bytes(b"keep this")
            service = SourceCleanupService()
            with patch.object(service, "ejectable_mount", return_value=source), patch.object(
                service, "_eject", return_value=(True, "Ejected")
            ) as eject, patch.object(service, "_validate_receipt") as validate:
                result = service.eject_source(source)
            self.assertTrue(result.ejected)
            self.assertEqual(result.deleted, 0)
            self.assertEqual(photo.read_bytes(), b"keep this")
            validate.assert_not_called()
            eject.assert_called_once_with(source)

    def test_quick_look_busy_retries_only_normal_ejection(self):
        command = ["diskutil", "eject", "/Volumes/Camera Card"]
        with patch("services.source_cleanup_service.platform.system", return_value="Darwin"), patch(
            "services.source_cleanup_service.subprocess.run",
            side_effect=[
                CompletedProcess(command, 1, stdout="", stderr=QUICK_LOOK_BUSY),
                CompletedProcess(command, 0, stdout="Disk ejected\n", stderr=""),
            ],
        ) as run, patch("services.source_cleanup_service.time.sleep") as sleep:
            ejected, message = SourceCleanupService()._eject(Path("/Volumes/Camera Card"))

        self.assertTrue(ejected)
        self.assertEqual(message, "Disk ejected")
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all(item.args[0] == command for item in run.call_args_list))
        sleep.assert_called_once_with(1)

    def test_persistent_quick_look_lock_stays_unsafe_and_explains_recovery(self):
        command = ["diskutil", "eject", "/Volumes/Camera Card"]
        with patch("services.source_cleanup_service.platform.system", return_value="Darwin"), patch(
            "services.source_cleanup_service.subprocess.run",
            return_value=CompletedProcess(command, 1, stdout="Eject failed", stderr=QUICK_LOOK_BUSY),
        ) as run, patch("services.source_cleanup_service.time.sleep") as sleep:
            ejected, message = SourceCleanupService()._eject(Path("/Volumes/Camera Card"))

        self.assertFalse(ejected)
        self.assertEqual(run.call_count, 3)
        self.assertTrue(all(item.args[0] == command for item in run.call_args_list))
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])
        self.assertIn("Close Quick Look previews", message)
        self.assertIn("eject the card in Finder", message)
        self.assertIn("Eject failed", message)
        self.assertIn(QUICK_LOOK_BUSY, message)

    def test_other_eject_failures_are_not_retried_and_keep_both_output_streams(self):
        for reason in ("Permission denied", "Unmount was dissented by PID 20 (/Applications/Editor)"):
            with self.subTest(reason=reason), patch(
                "services.source_cleanup_service.platform.system", return_value="Darwin"
            ), patch(
                "services.source_cleanup_service.subprocess.run",
                return_value=CompletedProcess([], 1, stdout="Eject failed\n", stderr=reason),
            ) as run, patch("services.source_cleanup_service.time.sleep") as sleep:
                ejected, message = SourceCleanupService()._eject(Path("/Volumes/Camera Card"))

            self.assertFalse(ejected)
            self.assertEqual(message, f"Eject failed\n{reason}")
            run.assert_called_once()
            sleep.assert_not_called()

    def test_eject_command_errors_stay_unsafe_without_retry(self):
        for error in (OSError("diskutil unavailable"), TimeoutExpired("diskutil", 30)):
            with self.subTest(error=error), patch(
                "services.source_cleanup_service.platform.system", return_value="Darwin"
            ), patch(
                "services.source_cleanup_service.subprocess.run", side_effect=error
            ) as run, patch("services.source_cleanup_service.time.sleep") as sleep:
                ejected, message = SourceCleanupService()._eject(Path("/Volumes/Camera Card"))

            self.assertFalse(ejected)
            self.assertEqual(message, str(error))
            run.assert_called_once()
            sleep.assert_not_called()

    def test_non_macos_unmount_is_not_retried(self):
        with patch("services.source_cleanup_service.platform.system", return_value="Linux"), patch(
            "services.source_cleanup_service.subprocess.run",
            return_value=CompletedProcess([], 1, stdout="", stderr=QUICK_LOOK_BUSY),
        ) as run, patch("services.source_cleanup_service.time.sleep") as sleep:
            ejected, _ = SourceCleanupService()._eject(Path("/media/card"))

        self.assertFalse(ejected)
        run.assert_called_once_with(
            ["umount", "/media/card"], check=False, capture_output=True, text=True, timeout=30
        )
        sleep.assert_not_called()
