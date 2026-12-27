"""Small helpers for writing application files safely."""

import json
import logging
import os
import stat
import sys
import tempfile

logger = logging.getLogger(__name__)


def write_json_atomic(path: str, data, **dump_args) -> None:
    """Write *data* as JSON to *path*, readable by the owner only.

    The file is written next to *path* and then renamed over it, so readers
    (and a crash or full disk halfway) see the old or the new content, never
    a half-written file.
    """
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")   # created with mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, **dump_args)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def restrict_new_files() -> None:
    """Keep files this process creates private to its account (not on Windows).

    PACS_UMASK overrides it, e.g. 027 when a group must read the received files.
    """
    if sys.platform == "win32":
        return
    try:
        mask = int(os.environ.get("PACS_UMASK", "077"), 8) & 0o777
    except ValueError:
        logger.warning("PACS_UMASK is not an octal number; using 077")
        mask = 0o077
    os.umask(mask)


def make_folder_private(path: str) -> None:
    """Take away access to an existing folder that other accounts still have."""
    if sys.platform == "win32" or not os.path.isdir(path):
        return
    mask = os.umask(0)
    os.umask(mask)
    try:
        now = stat.S_IMODE(os.stat(path).st_mode)
        if now & mask:
            os.chmod(path, now & ~mask)
    except OSError:
        logger.warning("Could not restrict access to %s", path, exc_info=True)
