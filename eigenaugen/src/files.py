"""Write files that no reader ever sees half-written."""

import os
from pathlib import Path

from eigenaugen.src.proc import ENCODING

TMP_SUFFIX = ".tmp"


def write_atomic(path: Path, text: str) -> None:
    """Replace PATH's contents with TEXT in one step; on failure PATH is
    as it was."""
    tmp = path.with_name(path.name + TMP_SUFFIX)
    try:
        tmp.write_text(text, encoding=ENCODING)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
