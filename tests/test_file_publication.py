import ctypes
import errno
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from services.file_publication import publish_new_file


class FilePublicationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.staged = self.folder / "output.tmp"
        self.staged.write_bytes(b"complete")
        self.destination = self.folder / "output.mp4"

    def test_publish_when_exclusive_rename_is_unsupported(self) -> None:
        with patch("services.file_publication._renamex_np", return_value=-1), patch(
            "services.file_publication.ctypes.get_errno", return_value=errno.ENOTSUP
        ):
            self.assertTrue(publish_new_file(self.staged, self.destination))

        self.assertEqual(self.destination.read_bytes(), b"complete")
        self.assertFalse(self.staged.exists())

    def test_concurrent_publishers_preserve_the_first_copy_with_fallback(self) -> None:
        second = self.folder / "second.tmp"
        second.write_bytes(b"second complete copy")
        original_contents = [self.staged.read_bytes(), second.read_bytes()]
        ready = Barrier(2)

        def unsupported_rename(*_args: object) -> int:
            ready.wait(timeout=5)
            ctypes.set_errno(errno.ENOTSUP)
            return -1

        with patch("services.file_publication._renamex_np", side_effect=unsupported_rename):
            with ThreadPoolExecutor(max_workers=2) as executor:
                first_future = executor.submit(publish_new_file, self.staged, self.destination)
                second_future = executor.submit(publish_new_file, second, self.destination)
                results = [first_future.result(), second_future.result()]

        self.assertCountEqual(results, [True, False])
        self.assertEqual(self.destination.read_bytes(), original_contents[results.index(True)])

    def test_existing_destination_is_preserved(self) -> None:
        self.destination.write_bytes(b"existing")

        self.assertFalse(publish_new_file(self.staged, self.destination))
        self.assertEqual(self.destination.read_bytes(), b"existing")
        self.assertEqual(self.staged.read_bytes(), b"complete")

    def test_other_rename_errors_still_surface(self) -> None:
        with patch("services.file_publication._renamex_np", return_value=-1), patch(
            "services.file_publication.ctypes.get_errno", return_value=errno.EACCES
        ):
            with self.assertRaises(PermissionError):
                publish_new_file(self.staged, self.destination)

        self.assertFalse(self.destination.exists())
        self.assertEqual(self.staged.read_bytes(), b"complete")
