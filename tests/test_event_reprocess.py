import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from imageio_ffmpeg import get_ffmpeg_exe
from PIL import Image

from backend_bridge import _import_media, _scan_media, _stream_import_media
from services.event_reprocess_service import EventReprocessService
from services.hash_service import HashService


class EventReprocessTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.folder = self.root / "Staff upload"
        self.folder.mkdir()
        self.destination = self.root / "2026.12.12 - Winter Festival"
        self.details = {
            "event_name": "Winter Festival", "event_date": "2026.12.12",
            "school_year": "2026-2027", "description": "School event",
            "keywords": ["Arts", "arts"], "grades": ["PYP"],
        }

    def photo(self, relative: str, color: str = "red") -> Path:
        path = self.folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 32), color).save(path)
        return path

    def payload(self, folder: Path | None = None) -> dict:
        folder = folder or self.folder
        scan = _scan_media({"source": str(folder), "reprocess": True})
        return {
            "source": str(folder), "event_folder": str(folder), "event_name": "Winter Festival",
            "brightness": 0, "session_gap_minutes": 20,
            "session_indexes": [],  # An event reprocess always includes every session.
            "selected_file_paths": [path for session in scan["sessions"] for path in session["file_paths"]],
            "reprocess_details": self.details,
        }

    def test_stream_reprocesses_nested_media_and_can_be_run_again(self) -> None:
        photo_a = self.photo("staff A/camera.jpg")
        photo_b = self.photo("staff B/nested/camera.jpg", "blue")
        photo_c = self.photo("Finals/final.jpg", "green")
        video = self.folder / "staff B/nested/movie.mp4"
        subprocess.run(
            [get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-f", "lavfi",
             "-i", "testsrc2=size=160x120:rate=24", "-t", "0.5",
             "-c:v", "libx264", str(video)], check=True, capture_output=True,
        )
        original_hashes = {HashService().sha256(path) for path in (photo_a, photo_b, photo_c, video)}
        notes = self.folder / "staff A/notes.txt"
        notes.write_text("keep me")
        metadata = self.folder / "Data/metadata.json"
        metadata.parent.mkdir()
        metadata.write_text(json.dumps({"event_id": "existing-id", "created": "2026-12-01"}))
        generated = self.photo("Unedited JPGs/Photos/old generated.jpg")
        old_generated_hash = HashService().sha256(generated)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            _stream_import_media(self.payload())
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(events[-1]["type"], "completed", events[-1])
        outcome = events[-1]["outcome"]
        self.assertEqual(outcome["event_folder"], str(self.destination))
        self.assertFalse(self.folder.exists())
        self.assertEqual((self.destination / "staff A/notes.txt").read_text(), "keep me")
        self.assertFalse((self.destination / "staff B").exists())
        self.assertTrue((self.destination / "Finals").is_dir())
        self.assertEqual(outcome["photos_imported"], 3)
        self.assertEqual(outcome["videos_imported"], 1)
        self.assertEqual(outcome["jpgs_generated"], 3)
        self.assertEqual(outcome["social_videos_generated"], 1)
        self.assertEqual(outcome["check"]["verified_original_count"], 4)
        self.assertEqual(outcome["check"]["warnings"], [])
        self.assertFalse(outcome["check"]["cleanup_allowed"])
        self.assertEqual(outcome["filmcraft"]["videos"], 1)
        photos = sorted((self.destination / "Raw/Photos").iterdir())
        videos = sorted((self.destination / "Raw/Videos").iterdir())
        self.assertEqual({path.name for path in photos}, {f"Winter Festival {i:03d}.jpg" for i in range(1, 4)})
        self.assertEqual([path.name for path in videos], ["Winter Festival clip 001.mp4"])
        self.assertEqual({HashService().sha256(path) for path in photos + videos}, original_hashes)
        self.assertEqual(HashService().sha256(self.destination / generated.relative_to(self.folder)), old_generated_hash)
        saved = json.loads((self.destination / "Data/metadata.json").read_text())
        self.assertEqual(saved["event_id"], "existing-id")
        self.assertEqual(saved["created"], "2026-12-01")
        self.assertEqual(saved["event_name"], "Winter Festival")
        self.assertEqual(saved["photo_count"], 3)
        self.assertEqual(saved["video_count"], 1)
        self.assertEqual(saved["keywords"], ["Arts"])

        repeated = _import_media(self.payload(self.destination))
        self.assertEqual(repeated["check"]["warnings"], [])
        self.assertEqual(repeated["check"]["verified_original_count"], 4)
        self.assertEqual(sorted((self.destination / "Raw/Photos").iterdir()), photos)
        self.assertEqual(sorted((self.destination / "Raw/Videos").iterdir()), videos)

    def test_collision_and_changed_scan_leave_the_source_intact(self) -> None:
        original = self.photo("nested/camera.jpg")
        payload = self.payload()
        self.destination.mkdir()
        with self.assertRaisesRegex(FileExistsError, "already exists"):
            _import_media(payload)
        self.assertTrue(original.exists())
        self.destination.rmdir()
        self.photo("new.jpg")
        with self.assertRaisesRegex(ValueError, "changed since the scan"):
            _import_media(payload)
        self.assertTrue(original.exists())
        self.assertFalse(self.destination.exists())

    def test_failed_hash_verification_restores_the_original_path(self) -> None:
        original = self.photo("nested/camera.jpg")
        contents = original.read_bytes()
        payload = self.payload()
        with patch.object(HashService, "sha256", side_effect=["original", "mismatch"]):
            result = _import_media(payload)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["check"]["verified_original_count"], 0)
        self.assertFalse(result["check"]["cleanup_allowed"])
        self.assertEqual((self.destination / "nested/camera.jpg").read_bytes(), contents)
        self.assertEqual(list((self.destination / "Raw/Photos").iterdir()), [])
        repeated = _import_media(self.payload(self.destination))
        self.assertEqual(repeated["check"]["verified_original_count"], 1)
        self.assertEqual(repeated["check"]["warnings"], [])

    def test_inspection_accepts_unformatted_folder_and_prefills_metadata(self) -> None:
        self.assertEqual(EventReprocessService().inspect(self.folder)["event_name"], "Staff upload")
        metadata = self.folder / "Data/metadata.json"
        metadata.parent.mkdir()
        metadata.write_text(json.dumps({
            "event_name": "Winter Festival", "date": "2026.12.12",
            "description": "existing", "grades": ["PYP"], "keywords": ["Arts"],
        }))
        info = EventReprocessService().inspect(self.folder)
        self.assertEqual(info["event_name"], "Winter Festival")
        self.assertEqual(info["event_date"], "2026.12.12")
        self.assertEqual(info["description"], "existing")


if __name__ == "__main__":
    unittest.main()
