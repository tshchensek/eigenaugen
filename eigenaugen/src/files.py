"""Write files that no reader ever sees half-written."""

import os
from pathlib import Path

from eigenaugen.src.proc import ENCODING

TMP_SUFFIX = ".tmp"


def _tmp(path: Path) -> Path:
    return path.with_name(path.name + TMP_SUFFIX)


def write_atomic(path: Path, text: str) -> None:
    """Replace PATH's contents with TEXT in one step; on failure PATH is
    as it was."""
    tmp = _tmp(path)
    try:
        tmp.write_text(text, encoding=ENCODING)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def write_new(path: Path, text: str) -> None:
    """Create PATH holding TEXT in one step; FileExistsError if PATH exists
    or another process is creating it."""
    tmp = _tmp(path)
    # Mode x: whoever creates TMP is the only one writing PATH, so nothing
    # can create PATH between the check and the rename.
    file = tmp.open("x", encoding=ENCODING)
    try:
        with file:
            file.write(text)
        if path.exists():
            raise FileExistsError(f"{path} exists")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
