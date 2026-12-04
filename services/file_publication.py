"""Publish finished files without replacing existing ECC outputs."""

import ctypes
import errno
import fcntl
import os
from pathlib import Path


_RENAME_EXCL = 0x00000004  # macOS SDK: fail if the destination already exists.
_renamex_np = getattr(ctypes.CDLL(None, use_errno=True), "renamex_np", None)
if _renamex_np is not None:
    _renamex_np.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    _renamex_np.restype = ctypes.c_int


def publish_new_file(staged: Path, destination: Path) -> bool:
    """Make a staged file visible at its final path, or return False if occupied."""
    if _renamex_np is not None:
        if _renamex_np(os.fsencode(staged), os.fsencode(destination), _RENAME_EXCL) == 0:
            return True
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            return False
        if error not in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS}:
            raise OSError(error, os.strerror(error), staged, None, destination)

    # On exFAT, serialize ECC publishers using the directory itself, then rename
    # the complete file under the same lock as the destination check.
    directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        if os.path.lexists(destination):
            return False
        os.replace(staged, destination)
        return True
    finally:
        os.close(directory)
