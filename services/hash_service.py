import hashlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


class HashService:
    """Generates and compares SHA-256 file hashes."""

    def sha256(self, file_path: Path, on_bytes: Callable[[int], None] | None = None) -> str:
        digest = hashlib.sha256()

        with file_path.open("rb") as file:
            for chunk in iter(lambda: file.read(4 * 1024 * 1024), b""):
                digest.update(chunk)
                if on_bytes is not None:
                    on_bytes(len(chunk))

        return digest.hexdigest()

    def verify(self, source: Path, destination: Path) -> bool:
        return self.sha256(source) == self.sha256(destination)

    def verify_concurrently(self, source: Path, destination: Path,
                            on_bytes: Callable[[int], None]) -> bool:
        """Read the card and archive in parallel, reporting bytes from both."""
        with ThreadPoolExecutor(max_workers=2) as workers:
            original = workers.submit(self.sha256, source, on_bytes)
            archived = workers.submit(self.sha256, destination, on_bytes)
            return original.result() == archived.result()
